"""문단 모양으로 넣은 자동 글머리표(0.5.4).

기호는 ``<hp:t>``가 아니라 header.xml의 paraPr → heading(BULLET) → bullet 정의에 있다.
"""

import subprocess
import sys
import zipfile

import pytest

import hwpx_tomd.core as core
from hwpx_tomd import convert, to_markdown
from test_xml_backends import _run

DOT = "\uf09f"  # 사용자 정의 영역(Wingdings)의 작은 점


def bullet(id_, char, *, use_image=0, checked_char="", checkable=0):
    return (f'<hh:bullet id="{id_}" char="{char}" checkedChar="{checked_char}" useImage="{use_image}">'
            f'<hh:paraHead level="0" checkable="{checkable}"/></hh:bullet>')


def header(*bullets, paras=None):
    """paraPr 0은 보통 문단, N은 N번째 글머리표를 쓰는 문단. 밑줄 charPr은 1."""
    if paras is None:
        paras = [("BULLET", n, 0) for n in range(1, len(bullets) + 1)]
    para_prs = '<hh:paraPr id="0" checked="0"><hh:heading type="NONE" idRef="0" level="0"/></hh:paraPr>' + "".join(
        f'<hh:paraPr id="{i}" checked="{checked}"><hh:heading type="{kind}" idRef="{ref}" level="0"/></hh:paraPr>'
        for i, (kind, ref, checked) in enumerate(paras, 1))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head"><hh:refList>'
        '<hh:charProperties><hh:charPr id="0"/><hh:charPr id="1"><hh:underline type="BOTTOM"/></hh:charPr></hh:charProperties>'
        f'<hh:bullets>{"".join(bullets)}</hh:bullets><hh:paraProperties>{para_prs}</hh:paraProperties>'
        "</hh:refList></hh:head>")


HANCOM = header(bullet(1, DOT), bullet(2, "-"))  # 한컴 저장본: id가 서로 다르다
CONVERTED = header(bullet(1, DOT), bullet(1, "-"))  # hwp2hwpx: id가 모두 1이고 idRef는 정의된 차례


def para(pp, inner, char=0):
    return f'<hp:p paraPrIDRef="{pp}"><hp:run charPrIDRef="{char}">{inner}</hp:run></hp:p>'


def t(text):
    return f"<hp:t>{text}</hp:t>"


def cell(col, row, inner, *, rowspan=1):
    return (f'<hp:tc><hp:cellAddr colAddr="{col}" rowAddr="{row}"/><hp:cellSpan colSpan="1" rowSpan="{rowspan}"/>'
            f"<hp:subList>{inner}</hp:subList></hp:tc>")


def table(*rows):
    return "<hp:tbl>" + "".join(f"<hp:tr>{r}</hp:tr>" for r in rows) + "</hp:tbl>"


def lines_of(path, **kw):
    return [ln for ln in to_markdown(path, **kw).splitlines() if ln]


@pytest.mark.parametrize("head", [HANCOM, CONVERTED], ids=["hancom-ids", "hwp2hwpx-ids"])
def test_bullet_in_body_and_cell(make_hwpx, head):
    body = (para(1, t("본문 점")) + para(2, t("본문 줄")) + para(0, t("보통"))
            + para(0, table(cell(0, 0, para(2, t("칸 줄")) + para(1, t("칸 점")) + para(0, t("칸 보통"))))))
    res = convert(make_hwpx(body, header_xml=head), cell_br=True)
    assert [ln for ln in res.markdown.splitlines() if ln] == [
        "• 본문 점", "- 본문 줄", "보통", "| - 칸 줄<br>• 칸 점<br>칸 보통 |", "| --- |"]
    assert res.recall == res.char_recall == 1.0
    assert res.warnings == []


def test_bullet_ids_out_of_order_are_looked_up_by_id(make_hwpx):
    head = header(bullet(7, "○"), bullet(3, "-"), paras=[("BULLET", 3, 0), ("BULLET", 7, 0)])
    assert lines_of(make_hwpx(para(1, t("가")) + para(2, t("나")), header_xml=head)) == ["- 가", "○ 나"]


def test_typed_symbol_and_bullet_both_kept(make_hwpx):
    """인쇄본에도 둘 다 찍힌다."""
    assert lines_of(make_hwpx(para(2, t("- 항목")), header_xml=HANCOM)) == ["- - 항목"]


def test_bullet_goes_before_first_text_once(make_hwpx):
    body = ('<hp:p paraPrIDRef="2"><hp:run charPrIDRef="0"><hp:t> </hp:t></hp:run><hp:run charPrIDRef="0"><hp:t>앞</hp:t>'
            + table(cell(0, 0, para(0, t("칸")))) + "<hp:t>뒤</hp:t></hp:run></hp:p>")
    assert lines_of(make_hwpx(body, header_xml=HANCOM)) == ["- 앞", "| 칸 |", "| --- |", "뒤"]


def test_empty_bullet_paragraph_has_no_symbol(make_hwpx):
    body = (para(1, "") + para(1, t("  ")) + para(1, table(cell(0, 0, para(1, "")) + cell(1, 0, para(0, t("값"))))))
    res = convert(make_hwpx(body, header_xml=HANCOM))
    assert [ln for ln in res.markdown.splitlines() if ln] == ["|  | 값 |", "| --- | --- |"]
    assert res.warnings == []


def _box(inner):
    return f"<hp:rect><hp:drawText><hp:subList>{inner}</hp:subList></hp:drawText></hp:rect>"


@pytest.mark.parametrize("in_cell", [False, True])
def test_inner_paragraphs_do_not_take_outer_bullet(make_hwpx, in_cell):
    """글상자의 문단에는 바깥 기호가 붙지 않고, 바깥 문단은 자기 첫 글에 기호를 받는다."""
    body = para(1, _box(para(0, t("상자 보통")) + para(2, t("상자 줄"))) + t("바깥 글"))
    want = ["상자 보통", "- 상자 줄", "• 바깥 글"]
    if in_cell:
        body = para(0, table(cell(0, 0, body)))
        assert lines_of(make_hwpx(body, header_xml=HANCOM), cell_br=True)[0] == "| " + "<br>".join(want) + " |"
    else:
        assert lines_of(make_hwpx(body, header_xml=HANCOM)) == want


def test_nested_table_does_not_take_outer_bullet(make_hwpx):
    inner = table(cell(0, 0, para(0, t("안 보통"))) + cell(1, 0, para(2, t("안 줄"))))
    body = para(0, table(cell(0, 0, para(1, t("바깥") + inner)) + cell(1, 0, para(0, t("옆")))))
    assert lines_of(make_hwpx(body, header_xml=HANCOM)) == [
        "| • 바깥 | 옆 |", "| --- | --- |", "| 안 보통 | - 안 줄 |", "| --- | --- |"]


def test_bullet_in_caption_and_note(make_hwpx):
    tbl = table(cell(0, 0, para(0, t("칸")))).replace(
        "<hp:tbl>", f'<hp:tbl><hp:caption side="TOP"><hp:subList>{para(2, t("캡션"))}</hp:subList></hp:caption>')
    note = f'<hp:ctrl><hp:footNote number="1" suffixChar=")"><hp:subList>{para(2, t("각주"))}</hp:subList></hp:footNote></hp:ctrl>'
    res = convert(make_hwpx(para(0, tbl) + para(1, note + t("본문")), header_xml=HANCOM))
    assert [ln for ln in res.markdown.splitlines() if ln] == ["- 캡션", "| 칸 |", "| --- |", "• 1)본문", "1) - 각주"]
    assert res.warnings == []


def test_merged_cell_fill_repeats_bullet(make_hwpx):
    body = para(0, table(cell(0, 0, para(1, t("머리")), rowspan=2) + cell(1, 0, para(0, t("하나"))),
                         cell(1, 1, para(0, t("둘")))))
    path = make_hwpx(body, header_xml=HANCOM)
    assert lines_of(path, merge_fill="vertical") == ["| • 머리 | 하나 |", "| --- | --- |", "| • 머리 | 둘 |"]
    assert lines_of(path) == ["| • 머리 | 하나 |", "| --- | --- |", "|  | 둘 |"]


def test_bullet_stays_outside_underline(make_hwpx):
    body = para(2, t("밑줄"), char=1) + para(2, t("   "), char=1)
    res = convert(make_hwpx(body, header_xml=HANCOM), underline=True)
    assert res.markdown.splitlines() == ["- <u>밑줄</u>", "- \\_\\_\\_"]
    assert res.warnings == []


def test_private_use_symbols_become_ordinary_characters(make_hwpx):
    codes = {"\uf0a2": "○", "\uf06c": "●", "\uf0a7": "▪", "\uf0fc": "✓", "\ue123": "•"}  # 마지막은 모양을 모르는 글자
    head = header(*(bullet(1, c) for c in codes))
    body = "".join(para(i, t("글")) for i in range(1, len(codes) + 1))
    assert lines_of(make_hwpx(body, header_xml=head)) == [f"{c} 글" for c in codes.values()]


def test_image_and_checkbox_bullets(make_hwpx):
    head = header(bullet(1, "?", use_image=1), bullet(1, "□", checked_char="\uf0fe", checkable=1),
                  paras=[("BULLET", 1, 0), ("BULLET", 2, 0), ("BULLET", 2, 1)])
    body = para(1, t("그림")) + para(2, t("빈 칸")) + para(3, t("체크"))
    assert lines_of(make_hwpx(body, header_xml=head)) == ["• 그림", "□ 빈 칸", "☑ 체크"]


def test_auto_numbers_are_not_bullets(make_hwpx):
    head = header(bullet(1, "-"), paras=[("NUMBER", 1, 0), ("OUTLINE", 1, 0)])
    res = convert(make_hwpx(para(1, t("번호")) + para(2, t("개요")), header_xml=head))
    assert res.markdown.splitlines() == ["번호", "개요"]
    assert res.warnings == []


def test_missing_header_converts_without_symbols(make_hwpx):
    res = convert(make_hwpx(para(1, t("항목"))))
    assert (res.markdown, res.warnings) == ("항목", [])


def test_broken_header_converts_and_warns(make_hwpx):
    res = convert(make_hwpx(para(1, t("항목")), header_xml="<hh:head"))
    assert res.markdown == "항목"
    assert len(res.warnings) == 1 and "header.xml" in res.warnings[0] and "글머리표" in res.warnings[0]


def test_damaged_header_entry_converts_and_warns(make_hwpx):
    """zip 안의 header.xml이 손상돼 꺼낼 수 없어도 본문은 변환한다."""
    path = make_hwpx(para(1, t("항목")), header_xml=HANCOM)
    with zipfile.ZipFile(path) as zf:
        info = zf.getinfo("Contents/header.xml")
    raw = bytearray(path.read_bytes())
    start = info.header_offset + 30 + len(info.filename)
    raw[start:start + info.compress_size] = b"\xff" * info.compress_size
    path.write_bytes(raw)
    res = convert(path)
    assert res.markdown == "항목"
    assert len(res.warnings) == 1 and "header.xml" in res.warnings[0]


@pytest.mark.parametrize("offset, value", [(10, 99), (10, 12), (8, 1)], ids=["method-99", "bzip2", "encrypted-flag"])
def test_unreadable_header_entry_converts_and_warns(make_hwpx, offset, value):
    """zip 목록의 header.xml 항목(압축 방식·암호화 표시)이 손상돼도 본문은 변환한다."""
    path = make_hwpx(para(1, t("항목")), header_xml=HANCOM)
    raw = bytearray(path.read_bytes())
    entry = raw.rfind(b"Contents/header.xml") - 46  # 중앙 디렉터리 항목의 시작
    assert raw[entry:entry + 4] == b"PK\x01\x02"
    raw[entry + offset] = value
    path.write_bytes(raw)
    res = convert(path)
    assert res.markdown == "항목"
    assert len(res.warnings) == 1 and "header.xml" in res.warnings[0]


def test_header_with_control_bytes_recovered(make_hwpx):
    head = HANCOM.replace("<hh:refList>", "<hh:refList>\x00")
    assert to_markdown(make_hwpx(para(2, t("항목")), header_xml=head)) == "- 항목"


def test_undefined_bullet_reference_warns(make_hwpx):
    res = convert(make_hwpx(para(1, t("항목")) + para(1, ""), header_xml=header(paras=[("BULLET", 5, 0)])))
    assert res.markdown == "항목"
    assert any("글머리표" in w and "1개" in w for w in res.warnings)


@pytest.mark.parametrize("other", [
    para(2, t("교사 의견")),
    para(2, t("학생은 스스로 정한다")),  # 첫 낱말이 사라진 문단의 첫 낱말로 시작한다
    para(0, t("- 학생 명단")),  # 직접 친 같은 기호
    para(0, table(cell(0, 0, para(2, t("학생 현황")), rowspan=2) + cell(1, 0, para(0, t("하나"))),
                  cell(1, 1, para(0, t("둘"))))),  # 채우기로 되풀이된 같은 글
], ids=["different", "prefix", "typed", "filled"])
def test_guard_reports_each_lost_bullet(make_hwpx, monkeypatch, other):
    """다른 문단에 같은 글자가 있어도 빠진 글머리표를 가리지 않는다."""
    path = make_hwpx(para(2, t("학생 현황")) + other, header_xml=HANCOM)
    assert convert(path, merge_fill=True).warnings == []
    real, calls = core.render_block_lines, []

    def drop_first(*a, **kw):
        calls.append(1)
        out = real(*a, **kw)
        return [] if len(calls) == 1 else out

    monkeypatch.setattr(core, "render_block_lines", drop_first)
    warnings = convert(path, merge_fill=True, recall_threshold=0).warnings
    assert len(warnings) == 1 and "글머리표" in warnings[0] and "-×1" in warnings[0]


def test_guard_no_false_alarm_on_escaped_pipe_in_cell(make_hwpx):
    body = para(0, table(cell(0, 0, para(2, t("\\|x\\| 노름")))))
    assert convert(make_hwpx(body, header_xml=HANCOM)).warnings == []


def test_guard_no_false_alarm_on_underlined_blank_before_table(make_hwpx):
    body = ('<hp:p paraPrIDRef="2"><hp:run charPrIDRef="1"><hp:t>   </hp:t></hp:run><hp:run charPrIDRef="0">'
            + table(cell(0, 0, para(0, t("칸")))) + "<hp:t>서명</hp:t></hp:run></hp:p>")
    res = convert(make_hwpx(body, header_xml=HANCOM), underline=True)
    assert [ln for ln in res.markdown.splitlines() if ln] == ["- \\_\\_\\_", "| 칸 |", "| --- |", "서명"]
    assert res.warnings == []


def test_guard_accepts_escapes_and_split_runs(make_hwpx):
    body = (para(2, "<hp:t>가|나 </hp:t>") + para(0, table(cell(0, 0, para(1, "<hp:t>|가|나</hp:t><hp:t>다</hp:t>"))))
            + para(1, "<hp:t> <hp:tab/>탭 뒤</hp:t>")
            + para(2, '<hp:ctrl><hp:autoNum num="3" numType="TABLE"/></hp:ctrl><hp:t>장</hp:t>'))
    assert convert(make_hwpx(body, header_xml=HANCOM)).warnings == []


def test_both_parsers_give_same_bullets(make_hwpx):
    body = para(1, t("점") + _box(para(2, t("줄")))) + para(0, table(cell(0, 0, para(2, t("칸")))))
    path = make_hwpx(body, header_xml=CONVERTED)
    stdlib = _run(path, "stdlib")["result"]
    assert [ln for ln in stdlib["markdown"].splitlines() if ln] == ["• 점", "- 줄", "| - 칸 |", "| --- |"]
    assert stdlib["warnings"] == []
    if subprocess.run([sys.executable, "-c", "from lxml import etree"], capture_output=True).returncode == 0:
        assert _run(path, "lxml")["result"] == stdlib
