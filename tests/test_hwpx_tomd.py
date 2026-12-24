"""hwpx_tomd 회귀 테스트.

세 결함(① tail 손실, ② 글상자 본문 누락, ③ 표 병합 무시)을 재현하는 합성
HWPX로 보존 여부를 단언하고, recall 자가검증·암호화 예외·파싱 오류·CLI 동작을
검증한다. 이 결함들은 회귀가 잦으므로 가드를 명시적으로 둔다.
"""

import re
import zipfile

import pytest

from hwpx_tomd import (
    ConversionResult,
    HwpxEncryptedError,
    HwpxParseError,
    convert,
    to_markdown,
)
from hwpx_tomd.cli import main
from hwpx_tomd.core import (
    count_images,
    _char_counts,
    _marker_counts,
    _multiset_recall,
    _underline_loss,
)


# --------------------------------------------------------------------------
# section0.xml 본문 조각 빌더
# --------------------------------------------------------------------------
def p(text):
    """하나의 <hp:t>를 가진 최상위 문단."""
    return f"<hp:p><hp:run><hp:t>{text}</hp:t></hp:run></hp:p>"


def tc(col, row, text, *, colspan=1, rowspan=1):
    """cellAddr/cellSpan과 본문을 가진 표 셀."""
    return (
        "<hp:tc>"
        f'<hp:cellAddr colAddr="{col}" rowAddr="{row}"/>'
        f'<hp:cellSpan colSpan="{colspan}" rowSpan="{rowspan}"/>'
        "<hp:subList>"
        f"<hp:p><hp:run><hp:t>{text}</hp:t></hp:run></hp:p>"
        "</hp:subList>"
        "</hp:tc>"
    )


# 결함 ①: <hp:t> 내부 tab/lineBreak 뒤 tail에 객관식 선택지가 들어 있다.
TAIL_P = (
    "<hp:p><hp:run>"
    "<hp:t>① 사과<hp:tab/>② 바나나<hp:lineBreak/>③ 포도</hp:t>"
    "</hp:run></hp:p>"
)

# 결함 ②: 도형(rect) 안 drawText의 subList에 본문이 들어 있다.
DRAWTEXT_P = (
    "<hp:p><hp:run>"
    "<hp:rect>"
    "<hp:drawText><hp:subList>"
    "<hp:p><hp:run><hp:t>글상자 안의 비밀 문장</hp:t></hp:run></hp:p>"
    "</hp:subList></hp:drawText>"
    "</hp:rect>"
    "</hp:run></hp:p>"
)

# 결함 ③: 첫 행이 colSpan=2로 병합된 2x2 표.
MERGED_TABLE = (
    "<hp:p><hp:run><hp:tbl>"
    "<hp:tr>" + tc(0, 0, "헤더", colspan=2) + "</hp:tr>"
    "<hp:tr>" + tc(0, 1, "에이") + tc(1, 1, "비이") + "</hp:tr>"
    "</hp:tbl></hp:run></hp:p>"
)

# 첫 열이 rowSpan=2로 세로 병합된 2x2 표(merge_fill 세로 병합 검증용).
ROWSPAN_TABLE = (
    "<hp:p><hp:run><hp:tbl>"
    "<hp:tr>" + tc(0, 0, "좌", rowspan=2) + tc(1, 0, "우상") + "</hp:tr>"
    "<hp:tr>" + tc(1, 1, "우하") + "</hp:tr>"
    "</hp:tbl></hp:run></hp:p>"
)

# 본문에 그림(hp:pic)이 박힌 문단. 이미지 안 텍스트는 XML에 없다(OCR 영역).
PIC_P = (
    "<hp:p><hp:run>"
    '<hp:pic><hp:img binaryItemIDRef="image1"/></hp:pic>'
    "</hp:run></hp:p>"
)

# 마커 가드 검증용: 최상위 <hp:run>(p로 감싸지 않음)에 객관식 마커가 있다.
# 렌더러는 최상위 <hp:p> 자식만 순회하므로 이 마커는 출력에서 빠진다. 즉 원본
# <hp:t>에는 있고(src 집계됨) 출력에는 없는 상황 = 렌더링 누락 = 가드가 발동.
ORPHAN_MARKER_RUN = (
    "<hp:run><hp:t>① 사과 ② 바나나 ③ 포도</hp:t></hp:run>"
)


# 셀 내부에 두 문단을 가진 단일 셀 표(cell_br 검증용).
MULTILINE_CELL_TABLE = (
    "<hp:p><hp:run><hp:tbl>"
    "<hp:tr>"
    "<hp:tc>"
    '<hp:cellAddr colAddr="0" rowAddr="0"/>'
    '<hp:cellSpan colSpan="1" rowSpan="1"/>'
    "<hp:subList>"
    "<hp:p><hp:run><hp:t>첫째 문단</hp:t></hp:run></hp:p>"
    "<hp:p><hp:run><hp:t>둘째 문단</hp:t></hp:run></hp:p>"
    "</hp:subList>"
    "</hp:tc>"
    "</hp:tr>"
    "</hp:tbl></hp:run></hp:p>"
)


# --------------------------------------------------------------------------
# 결함 회귀 가드
# --------------------------------------------------------------------------
def test_defect1_tail_text_preserved(make_hwpx):
    """결함 ①: tab/lineBreak tail의 객관식 선택지가 보존되어야 한다."""
    md = to_markdown(make_hwpx(TAIL_P))
    assert "① 사과 ② 바나나 ③ 포도" in md
    assert "바나나" in md  # tab.tail
    assert "포도" in md  # lineBreak.tail


def test_defect2_drawtext_body_collected(make_hwpx):
    """결함 ②: 글상자(drawText) 내부 본문이 수집되어야 한다."""
    md = to_markdown(make_hwpx(DRAWTEXT_P))
    assert "글상자 안의 비밀 문장" in md


def test_defect3_merged_table_grid(make_hwpx):
    """결함 ③: 병합 셀이 그리드에 정확히 배치되고 열 정렬이 유지되어야 한다."""
    md = to_markdown(make_hwpx(MERGED_TABLE))
    table_lines = [ln for ln in md.splitlines() if ln.startswith("|")]
    assert table_lines[0] == "| 헤더 |  |"  # colSpan=2 -> 덮인 칸은 빈 칸
    assert table_lines[1] == "| --- | --- |"
    assert table_lines[2] == "| 에이 | 비이 |"


# --------------------------------------------------------------------------
# 공개 API
# --------------------------------------------------------------------------
def test_convert_returns_dataclass(make_hwpx):
    result = convert(make_hwpx(p("간단한 문장 하나")))
    assert isinstance(result, ConversionResult)
    assert isinstance(result.markdown, str)
    assert "간단한 문장 하나" in result.markdown


def test_recall_full_on_clean_doc(make_hwpx):
    """결함이 모두 잡힌 문서는 recall 1.0, 경고 없음이어야 한다."""
    body = TAIL_P + DRAWTEXT_P + MERGED_TABLE + p("추가 본문 문단입니다")
    result = convert(make_hwpx(body))
    assert result.recall == 1.0
    assert result.warnings == []


def test_recall_empty_doc(make_hwpx):
    """추출 단어가 없는 문서는 recall 1.0으로 본다(누락 없음)."""
    result = convert(make_hwpx(""))
    assert result.recall == 1.0
    assert result.warnings == []


def test_cell_br_option(make_hwpx):
    path = make_hwpx(MULTILINE_CELL_TABLE)
    assert "첫째 문단 둘째 문단" in to_markdown(path)
    assert "첫째 문단<br>둘째 문단" in to_markdown(path, cell_br=True)


def test_accepts_str_and_path(make_hwpx):
    path = make_hwpx(p("경로 타입 테스트"))
    assert to_markdown(path) == to_markdown(str(path))


# --------------------------------------------------------------------------
# 신규: 이미지 존재 경고 (self-recall의 맹점 보완)
# --------------------------------------------------------------------------
def test_image_count_and_warning(make_hwpx):
    """본문에 그림이 있으면 image_count가 잡히고 경고가 추가되어야 한다.
    이미지 안 텍스트는 XML에 없어 self-recall은 1.0이지만(맹점), 경고로 알린다."""
    result = convert(make_hwpx(p("본문 텍스트") + PIC_P))
    assert result.image_count == 1
    assert result.recall == 1.0  # 텍스트 누락은 없음
    assert any("이미지" in w for w in result.warnings)


def test_multiple_images_counted(make_hwpx):
    result = convert(make_hwpx(PIC_P + p("사이 본문") + PIC_P))
    assert result.image_count == 2
    assert count_images  # 헬퍼가 공개되어 있음


def test_no_image_no_warning(make_hwpx):
    """그림이 없으면 image_count=0, 이미지 경고도 없어야 한다(오탐 방지)."""
    result = convert(make_hwpx(p("그림 없는 깨끗한 문서")))
    assert result.image_count == 0
    assert not any("이미지" in w for w in result.warnings)


def test_cli_image_warning_to_stderr(make_hwpx, capsys):
    code = main([str(make_hwpx(p("본문") + PIC_P)), "--stdout"])
    assert code == 0
    assert "이미지" in capsys.readouterr().err


# --------------------------------------------------------------------------
# 신규: merge_fill (병합 칸 채우기 옵션)
# --------------------------------------------------------------------------
def test_merge_fill_colspan(make_hwpx):
    """가로 병합(colSpan=2): 기본은 빈 칸, merge_fill이면 시작 칸 값으로 채움."""
    path = make_hwpx(MERGED_TABLE)
    default = [ln for ln in to_markdown(path).splitlines() if ln.startswith("|")]
    filled = [ln for ln in to_markdown(path, merge_fill=True).splitlines()
              if ln.startswith("|")]
    assert default[0] == "| 헤더 |  |"          # 기본: 덮인 칸 빈 칸
    assert filled[0] == "| 헤더 | 헤더 |"        # merge_fill: 같은 값
    assert filled[2] == "| 에이 | 비이 |"        # 비병합 행은 그대로


def test_merge_fill_rowspan(make_hwpx):
    """세로 병합(rowSpan=2): merge_fill이면 아래 칸도 시작 칸 값으로 채움."""
    path = make_hwpx(ROWSPAN_TABLE)
    default = [ln for ln in to_markdown(path).splitlines() if ln.startswith("|")]
    filled = [ln for ln in to_markdown(path, merge_fill=True).splitlines()
              if ln.startswith("|")]
    assert default[0] == "| 좌 | 우상 |"
    assert default[2] == "|  | 우하 |"           # 기본: 덮인 칸 빈 칸
    assert filled[2] == "| 좌 | 우하 |"          # merge_fill: 위 값 채움


def test_merge_fill_recall_unaffected(make_hwpx):
    """merge_fill은 값 반복일 뿐이라 recall(집합 기반)에 영향이 없어야 한다."""
    body = MERGED_TABLE + ROWSPAN_TABLE
    assert convert(make_hwpx(body), merge_fill=True).recall == 1.0


def test_cli_merge_fill(make_hwpx, capsys):
    code = main([str(make_hwpx(MERGED_TABLE)), "--stdout", "--merge-fill"])
    assert code == 0
    assert "| 헤더 | 헤더 |" in capsys.readouterr().out


# --------------------------------------------------------------------------
# 신규: char_recall (글자 멀티셋 recall: 단어 집합 recall의 맹점 보완)
# --------------------------------------------------------------------------
def test_multiset_recall_math():
    """멀티셋 recall: matched = Σ min(src, out) / Σ src. 반복 손실을 감지한다."""
    assert _multiset_recall(_char_counts("가가"), _char_counts("가")) == 0.5
    assert _multiset_recall(_char_counts("가가a1"), _char_counts("y 가 가 a 1")) == 1.0
    assert _multiset_recall(_char_counts(""), _char_counts("무엇이든")) == 1.0  # 빈 src


def test_char_counts_only_content_chars():
    """글자 멀티셋은 한글·영문·숫자만 센다(공백·기호·마커 제외)."""
    assert dict(_char_counts("가 나!a1 ②")) == {"가": 1, "나": 1, "a": 1, "1": 1}


def test_char_recall_full_on_clean_doc(make_hwpx):
    """결함이 모두 잡힌 문서는 char_recall도 1.0이어야 한다(반복·숫자 손실 없음)."""
    body = TAIL_P + DRAWTEXT_P + MERGED_TABLE + p("추가 본문 12345 반복 반복")
    result = convert(make_hwpx(body))
    assert result.char_recall == 1.0
    assert result.recall == 1.0
    assert result.warnings == []


def test_char_recall_field_default(make_hwpx):
    """char_recall 필드가 결과에 존재하고 기본 문서에서 1.0이어야 한다."""
    result = convert(make_hwpx(p("간단한 본문")))
    assert hasattr(result, "char_recall")
    assert result.char_recall == 1.0


# --------------------------------------------------------------------------
# 신규: 마커 보존 가드 (①②③ 등 객관식 선택지가 렌더링 중 누락되면 경고)
# --------------------------------------------------------------------------
def test_marker_counts_enclosed_alphanumerics():
    """둘러싸인 영숫자 블록(U+2460~U+24FF) 마커만 멀티셋으로 센다."""
    assert dict(_marker_counts("① a ② ② ③ 가나1")) == {"①": 1, "②": 2, "③": 1}


def test_marker_guard_no_false_positive(make_hwpx):
    """정상 보존되는 문서(tail의 ①②③)는 마커 경고가 없어야 한다(오탐 방지)."""
    result = convert(make_hwpx(TAIL_P))
    assert "① 사과 ② 바나나 ③ 포도" in result.markdown
    assert not any("마커" in w for w in result.warnings)
    assert result.char_recall == 1.0


def test_marker_guard_fires_on_loss(make_hwpx):
    """원본<hp:t>에 있던 마커가 출력에서 빠지면 임계값과 무관하게 경고한다."""
    result = convert(make_hwpx(p("정상 본문") + ORPHAN_MARKER_RUN))
    # 마커가 출력에서 사라졌으므로 마커 경고가 떠야 한다.
    assert any("마커" in w for w in result.warnings)
    # 손실된 마커 ①②③이 경고 문구에 적시되어야 한다.
    marker_warn = next(w for w in result.warnings if "마커" in w)
    assert "①" in marker_warn and "②" in marker_warn and "③" in marker_warn
    # 멀티셋 char_recall도 1.0 미만으로 손실을 반영한다.
    assert result.char_recall < 1.0


def test_cli_marker_warning_to_stderr(make_hwpx, capsys):
    code = main([str(make_hwpx(p("본문") + ORPHAN_MARKER_RUN)), "--stdout"])
    assert code == 0
    assert "마커" in capsys.readouterr().err


# --------------------------------------------------------------------------
# 오류 경로
# --------------------------------------------------------------------------
def test_encrypted_raises(make_hwpx):
    path = make_hwpx(p("암호화된 내용"), encrypted=True)
    with pytest.raises(HwpxEncryptedError):
        to_markdown(path)


def test_no_section_raises(tmp_path):
    path = tmp_path / "nosection.hwpx"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/hwp+zip")
    with pytest.raises(HwpxParseError):
        to_markdown(path)


def test_bad_zip_raises(tmp_path):
    path = tmp_path / "bad.hwpx"
    path.write_bytes(b"this is not a zip file")
    with pytest.raises(HwpxParseError):
        to_markdown(path)


def test_broken_section_xml_raises(tmp_path):
    """zip은 정상이나 section XML이 손상된 경우 lxml 예외가 아니라
    HwpxParseError로 감싸져야 한다(모든 파싱 실패는 HwpxError 한 계층)."""
    path = tmp_path / "broken.hwpx"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/hwp+zip")
        zf.writestr("Contents/section0.xml", "<hs:sec><hp:p><unclosed")
    with pytest.raises(HwpxParseError):
        to_markdown(path)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def test_cli_writes_md_file(make_hwpx):
    path = make_hwpx(p("CLI 파일 출력 문장"))
    code = main([str(path)])
    assert code == 0
    out_md = path.with_suffix(".md")
    assert out_md.exists()
    assert "CLI 파일 출력 문장" in out_md.read_text(encoding="utf-8")


def test_cli_output_option(make_hwpx, tmp_path):
    path = make_hwpx(p("출력 경로 지정"))
    target = tmp_path / "custom.md"
    code = main([str(path), "-o", str(target)])
    assert code == 0
    assert target.exists()
    assert "출력 경로 지정" in target.read_text(encoding="utf-8")


def test_cli_stdout(make_hwpx, capsys):
    path = make_hwpx(p("표준출력 문장"))
    code = main([str(path), "--stdout"])
    assert code == 0
    assert "표준출력 문장" in capsys.readouterr().out


def test_cli_missing_file(tmp_path):
    code = main([str(tmp_path / "does_not_exist.hwpx")])
    assert code == 2


def test_cli_encrypted_exit_code(make_hwpx, capsys):
    path = make_hwpx(p("내용"), encrypted=True)
    code = main([str(path)])
    assert code == 3
    assert "암호화" in capsys.readouterr().err


# --------------------------------------------------------------------------
# 이미지 추출
# --------------------------------------------------------------------------
def test_image_dir_none_keeps_current_behavior(make_hwpx):
    """image_dir 미지정 시 현행 동작 불변: 참조 없음, 추출 0, 맵 빈 dict, 경고 카운트 유지."""
    src = make_hwpx(PIC_P, bindata={"image1.jpg": b"JPEGDATA"})
    result = convert(src)
    assert "![image]" not in result.markdown
    assert result.extracted_images == 0
    assert result.image_map == {}
    assert result.image_count == 1  # 경고용 pic 카운트는 그대로


def test_bindata_files_stem_match(make_hwpx):
    from hwpx_tomd.core import _bindata_files
    src = make_hwpx(PIC_P, bindata={"image1.jpg": b"x", "image8.wmf": b"y"})
    import zipfile
    with zipfile.ZipFile(src) as zf:
        m = _bindata_files(zf)
    assert m["image1"] == "BinData/image1.jpg"
    assert m["image8"] == "BinData/image8.wmf"


def test_ocr_eligible():
    from hwpx_tomd.core import _ocr_eligible
    assert _ocr_eligible("jpg") is True
    assert _ocr_eligible("PNG") is True
    assert _ocr_eligible("wmf") is False
    assert _ocr_eligible("") is False


def test_image_ref_inserted_reading_order(make_hwpx):
    """_render_roots에 image_ctx를 주면 pic 위치에 참조가 삽입된다."""
    import zipfile
    from hwpx_tomd.core import (
        _read_section_roots, _render_roots, _bindata_files, _ImageCtx,
    )
    src = make_hwpx(p("앞 문단") + PIC_P + p("뒤 문단"),
                    bindata={"image1.jpg": b"x"})
    roots, _ = _read_section_roots(src)
    with zipfile.ZipFile(src) as zf:
        id_to_file = _bindata_files(zf)
    ctx = _ImageCtx(id_to_file, "img/")
    md, _, _ = _render_roots(roots, cell_br=False, image_ctx=ctx)
    assert "![image](img/image1.jpg)" in md
    assert ctx.used == {"image1": "image1.jpg"}
    assert md.index("앞 문단") < md.index("![image]") < md.index("뒤 문단")


def test_image_extracted_and_mapped(make_hwpx, tmp_path):
    src = make_hwpx(PIC_P, bindata={"image1.jpg": b"JPEGDATA"})
    out = tmp_path / "imgs"
    result = convert(src, image_dir=str(out))
    assert (out / "image1.jpg").read_bytes() == b"JPEGDATA"
    assert result.extracted_images == 1
    assert "![image](image1.jpg)" in result.markdown
    assert result.image_map == {
        "![image](image1.jpg)": {
            "image_id": "image1", "file": "image1.jpg", "ext": "jpg",
            "ocr_eligible": True, "ko_alt": None,
        }
    }


def test_image_prefix_applied(make_hwpx, tmp_path):
    src = make_hwpx(PIC_P, bindata={"image1.jpg": b"x"})
    result = convert(src, image_dir=str(tmp_path / "i"), image_ref_prefix="img/")
    assert "![image](img/image1.jpg)" in result.markdown
    assert result.image_map["![image](img/image1.jpg)"]["file"] == "img/image1.jpg"


def test_duplicate_image_extracted_once(make_hwpx, tmp_path):
    src = make_hwpx(PIC_P + PIC_P, bindata={"image1.jpg": b"x"})
    result = convert(src, image_dir=str(tmp_path / "i"))
    assert result.markdown.count("![image](image1.jpg)") == 2  # 참조 2회
    assert result.extracted_images == 1                          # 파일 1개
    assert len(result.image_map) == 1


def test_wmf_not_ocr_eligible(make_hwpx, tmp_path):
    body = '<hp:p><hp:run><hp:pic><hp:img binaryItemIDRef="image8"/></hp:pic></hp:run></hp:p>'
    src = make_hwpx(body, bindata={"image8.wmf": b"x"})
    result = convert(src, image_dir=str(tmp_path / "i"))
    assert result.image_map["![image](image8.wmf)"]["ocr_eligible"] is False


def test_image_warning_mentions_extracted(make_hwpx, tmp_path):
    src = make_hwpx(PIC_P + PIC_P, bindata={"image1.jpg": b"x"})
    result = convert(src, image_dir=str(tmp_path / "i"))
    joined = " ".join(result.warnings)
    assert "추출" in joined and "OCR" in joined  # 추출 완료 + OCR 필요 안내


def test_image_warning_unchanged_without_dir(make_hwpx):
    src = make_hwpx(PIC_P, bindata={"image1.jpg": b"x"})
    result = convert(src)
    assert any("이미지 1개" in w for w in result.warnings)


def test_to_markdown_passes_image_dir(make_hwpx, tmp_path):
    src = make_hwpx(PIC_P, bindata={"image1.jpg": b"x"})
    md = to_markdown(src, image_dir=str(tmp_path / "i"))
    assert "![image](image1.jpg)" in md
    assert (tmp_path / "i" / "image1.jpg").exists()


def test_cli_image_dir_writes_map(make_hwpx, tmp_path):
    import json
    src = make_hwpx(PIC_P, bindata={"image1.jpg": b"x"})
    out = tmp_path / "imgs"
    rc = main([str(src), "--stdout", "--image-dir", str(out), "--image-prefix", "img/"])
    assert rc == 0
    assert (out / "image1.jpg").exists()
    m = json.loads((out / "_image_map.json").read_text(encoding="utf-8"))
    assert "![image](img/image1.jpg)" in m


def test_wmf_warning_text(make_hwpx, tmp_path):
    body = '<hp:p><hp:run><hp:pic><hp:img binaryItemIDRef="image8"/></hp:pic></hp:run></hp:p>'
    src = make_hwpx(body, bindata={"image8.wmf": b"x"})
    result = convert(src, image_dir=str(tmp_path / "i"))
    joined = " ".join(result.warnings)
    assert "비래스터" in joined and "OCR/Vision 부적합" in joined


# --------------------------------------------------------------------------
# XML 1.0 불법 제어문자 방어 (hwp2hwpx 변환본, 이슈 #1)
# --------------------------------------------------------------------------
# hwp2hwpx-1.0.0.jar가 HWP 하이퍼링크 필드의 Command 문자열을 NUL 패딩째로
# XML에 써 넣어, lxml이 "Premature end of data"로 파싱을 중단하는 사례.
NUL_FIELD = (
    '<hp:fieldBegin><hp:parameters>'
    '<hp:stringParam name="Command" xml:space="preserve">'
    "http://example.com" + "\x00" * 32 + "</hp:stringParam>"
    "</hp:parameters></hp:fieldBegin>"
)


def test_nul_bytes_in_section_xml_parsed(make_hwpx):
    """NUL(0x00)이 섞인 section XML도 sanitize 후 정상 변환된다."""
    src = make_hwpx(p("앞 문단") + NUL_FIELD + p("뒤 문단"))
    result = convert(src)
    assert "앞 문단" in result.markdown
    assert "뒤 문단" in result.markdown
    assert "\x00" not in result.markdown


def test_nul_bytes_warning_emitted(make_hwpx):
    """제어문자를 실제로 제거했으면 경고 한 줄을 남긴다(조용한 수정 방지)."""
    src = make_hwpx(p("본문") + NUL_FIELD)
    joined = " ".join(convert(src).warnings)
    assert "제어문자" in joined and "Contents/section0.xml" in joined


def test_legal_whitespace_preserved(make_hwpx):
    """탭·개행은 XML 1.0 합법이라 제거 대상이 아니다. sanitize를 거친 문서가
    같은 본문의 정상 문서와 글자 단위로 같은 결과를 내는지로 확인한다."""
    body = p("앞\t중\n간\r뒤") + p("다음 줄")
    clean = make_hwpx(body, name="clean.hwpx")
    dirty = make_hwpx(body + NUL_FIELD, name="dirty.hwpx")
    assert convert(dirty).markdown == convert(clean).markdown


def test_broken_xml_still_raises_after_sanitize(tmp_path):
    """제어문자 제거로도 살릴 수 없는 손상은 여전히 HwpxParseError."""
    path = tmp_path / "broken_nul.hwpx"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/hwp+zip")
        zf.writestr("Contents/section0.xml", "<hs:sec><hp:p>\x00<unclosed")
    with pytest.raises(HwpxParseError) as exc:
        to_markdown(path)
    # 첫 예외(제어문자 위치)가 아니라 재시도 예외를 보고해야 진단이 정확하다.
    assert "제어문자를 제거하고 재시도" in str(exc.value)


def test_sanitize_warning_lists_each_section(tmp_path):
    """section이 여럿이면 제거가 일어난 section을 모두 경고에 나열한다."""
    path = tmp_path / "multi.hwpx"
    header = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" '
        'xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/hwp+zip")
        for i, text in enumerate(["첫 장", "둘째 장"]):
            zf.writestr(
                f"Contents/section{i}.xml", header + p(text) + NUL_FIELD + "</hs:sec>"
            )
    result = convert(path)
    assert "첫 장" in result.markdown and "둘째 장" in result.markdown
    warn = next(w for w in result.warnings if "제어문자" in w)
    assert "Contents/section0.xml" in warn and "Contents/section1.xml" in warn


# --------------------------------------------------------------------------
# 결함 ④: 한 문단이 서식(charPr)마다 여러 <hp:run>으로 갈릴 때 run 경계에
# 공백이 끼어 "내용은 파란색으로"가 "내용 은 파란색 으로"로 깨졌다.
# --------------------------------------------------------------------------
MULTI_RUN_P = (
    "<hp:p>"
    '<hp:run charPrIDRef="1"><hp:t>수정된 내용</hp:t></hp:run>'
    '<hp:run charPrIDRef="2"><hp:t>은 </hp:t></hp:run>'
    '<hp:run charPrIDRef="3"><hp:t>파란색</hp:t></hp:run>'
    '<hp:run charPrIDRef="2"><hp:t>으로 표시하였습니다.</hp:t></hp:run>'
    "</hp:p>"
)

MULTI_RUN_CELL = (
    "<hp:p><hp:run><hp:tbl>"
    "<hp:tr><hp:tc>"
    '<hp:cellAddr colAddr="0" rowAddr="0"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
    "<hp:subList><hp:p>"
    '<hp:run charPrIDRef="1"><hp:t>아침자습지도 및</hp:t></hp:run>'
    '<hp:run charPrIDRef="2"><hp:t> 조례,</hp:t></hp:run>'
    '<hp:run charPrIDRef="1"><hp:t> 독서지도</hp:t></hp:run>'
    "</hp:p></hp:subList>"
    "</hp:tc></hp:tr>"
    "</hp:tbl></hp:run></hp:p>"
)


def test_multi_run_paragraph_joins_without_inserted_space(make_hwpx):
    """서식 경계로 나뉜 run들은 원문 그대로 이어 붙여야 한다(공백 삽입 금지)."""
    result = convert(make_hwpx(MULTI_RUN_P))
    assert "수정된 내용은 파란색으로 표시하였습니다." in result.markdown
    assert "내용 은" not in result.markdown


def test_multi_run_cell_joins_without_inserted_space(make_hwpx):
    """표 셀 안의 다중 run도 동일하게 원문 공백만 유지한다."""
    result = convert(make_hwpx(MULTI_RUN_CELL))
    assert "아침자습지도 및 조례, 독서지도" in result.markdown


# 결함 ⑤: 셀 안의 중첩표를 평탄화할 때 셀 경계가 사라져 단어가 붙는다.
NESTED_TBL_CELL = (
    "<hp:p><hp:run><hp:tbl>"
    "<hp:tr><hp:tc>"
    '<hp:cellAddr colAddr="0" rowAddr="0"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
    "<hp:subList>"
    "<hp:p><hp:run><hp:t>수업과 학습지도</hp:t></hp:run></hp:p>"
    "<hp:p><hp:run><hp:tbl><hp:tr>"
    '<hp:tc><hp:cellAddr colAddr="0" rowAddr="0"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
    "<hp:subList><hp:p><hp:run><hp:t>생활지도와</hp:t></hp:run></hp:p></hp:subList></hp:tc>"
    '<hp:tc><hp:cellAddr colAddr="1" rowAddr="0"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
    "<hp:subList><hp:p><hp:run><hp:t>학급경영</hp:t></hp:run></hp:p></hp:subList></hp:tc>"
    "</hp:tr></hp:tbl></hp:run></hp:p>"
    "</hp:subList>"
    "</hp:tc></hp:tr>"
    "</hp:tbl></hp:run></hp:p>"
)


def test_nested_table_in_cell_keeps_paragraph_boundaries(make_hwpx):
    """중첩표는 바깥 표 뒤에 별도 표로 나오고 셀 경계가 접합되지 않아야 한다(0.3.0 호이스팅)."""
    result = convert(make_hwpx(NESTED_TBL_CELL), cell_br=True)
    assert "| 수업과 학습지도 |" in result.markdown
    assert "| 생활지도와 | 학급경영 |" in result.markdown
    assert "학습지도생활지도와" not in result.markdown


# 결함 ⑥: 표·그림의 <hp:caption>(「<표 Ⅰ-1> …」)이 통째로 빠졌다. 캡션은 본문이며
# 단어 recall은 목차에 같은 문구가 있으면 손실을 못 잡는다.
def _tbl_with_caption(side):
    return (
        "<hp:p><hp:run><hp:tbl>"
        f'<hp:caption side="{side}"><hp:subList>'
        "<hp:p><hp:run><hp:t>&lt;표 1&gt; 현황</hp:t></hp:run></hp:p>"
        "</hp:subList></hp:caption>"
        "<hp:tr>" + tc(0, 0, "값") + "</hp:tr>"
        "</hp:tbl></hp:run></hp:p>"
    )


def test_table_caption_bottom_rendered_after_table(make_hwpx):
    md = convert(make_hwpx(_tbl_with_caption("BOTTOM"))).markdown
    assert "<표 1> 현황" in md
    assert md.index("| 값 |") < md.index("<표 1> 현황")


def test_table_caption_top_rendered_before_table(make_hwpx):
    md = convert(make_hwpx(_tbl_with_caption("TOP"))).markdown
    assert md.index("<표 1> 현황") < md.index("| 값 |")


# --------------------------------------------------------------------------
# 0.3.0: 2차 검수(2026-09)에서 드러난 구조 손실 5종
# --------------------------------------------------------------------------
def _cell(col, row, inner_xml, *, colspan=1, rowspan=1):
    """subList 내용을 직접 주는 셀 빌더(중첩표·도형 검증용)."""
    return (
        "<hp:tc>"
        f'<hp:cellAddr colAddr="{col}" rowAddr="{row}"/>'
        f'<hp:cellSpan colSpan="{colspan}" rowSpan="{rowspan}"/>'
        f"<hp:subList>{inner_xml}</hp:subList>"
        "</hp:tc>"
    )


AUTONUM_CAPTION_TABLE = (
    "<hp:p><hp:run><hp:tbl>"
    '<hp:caption side="TOP"><hp:subList><hp:p><hp:run>'
    "<hp:t>&lt;표 Ⅱ-</hp:t>"
    '<hp:ctrl><hp:autoNum num="3" numType="TABLE">'
    '<hp:autoNumFormat type="DIGIT" userChar="" prefixChar="" suffixChar="" supscript="0"/>'
    "</hp:autoNum></hp:ctrl>"
    "<hp:t>&gt; 현황</hp:t>"
    "</hp:run></hp:p></hp:subList></hp:caption>"
    "<hp:tr>" + tc(0, 0, "값") + "</hp:tr>"
    "</hp:tbl></hp:run></hp:p>"
)


def test_autonum_caption_number_rendered(make_hwpx):
    """캡션의 자동 번호 필드(<hp:autoNum num>)가 글자로 풀려야 한다(「<표 Ⅱ->」 회귀)."""
    md = convert(make_hwpx(AUTONUM_CAPTION_TABLE)).markdown
    assert "<표 Ⅱ-3> 현황" in md
    assert "<표 Ⅱ->" not in md


INNER_TABLE = (
    "<hp:tbl>"
    "<hp:tr>" + tc(0, 0, "책무") + tc(1, 0, "과업") + "</hp:tr>"
    "<hp:tr>" + tc(0, 1, "교수학습", rowspan=2) + tc(1, 1, "1. 자율장학") + "</hp:tr>"
    "<hp:tr>" + tc(1, 2, "2. 전문학습공동체") + "</hp:tr>"
    "</hp:tbl>"
)

WRAPPER_TABLE = (
    "<hp:p><hp:run><hp:tbl>"
    "<hp:tr>" + _cell(0, 0, "<hp:p><hp:run>" + INNER_TABLE + "</hp:run></hp:p>") + "</hp:tr>"
    "</hp:tbl></hp:run></hp:p>"
)


def test_wrapper_table_unwrapped_to_inner_grid(make_hwpx):
    """1×1 래퍼 표의 유일한 내용이 표 하나면 안쪽 표를 그 자리에 렌더한다(직무 도식 회귀)."""
    md = to_markdown(make_hwpx(WRAPPER_TABLE), merge_fill=True)
    rows = [ln for ln in md.splitlines() if ln.startswith("|")]
    assert rows[0] == "| 책무 | 과업 |"
    assert rows[2] == "| 교수학습 | 1. 자율장학 |"
    assert rows[3] == "| 교수학습 | 2. 전문학습공동체 |"
    assert "<br>" not in md


NESTED_WITH_TEXT = (
    "<hp:p><hp:run><hp:tbl>"
    "<hp:tr>" + _cell(
        0, 0,
        "<hp:p><hp:run><hp:t>[별표4] 자격기준</hp:t></hp:run></hp:p>"
        "<hp:p><hp:run>"
        "<hp:tbl>"
        "<hp:tr>" + tc(0, 0, "지원유형") + tc(1, 0, "자격기준") + "</hp:tr>"
        "<hp:tr>" + tc(0, 1, "제1유형") + tc(1, 1, "가능한 사람") + "</hp:tr>"
        "</hp:tbl>"
        "</hp:run></hp:p>",
    ) + "</hp:tr>"
    "</hp:tbl></hp:run></hp:p>"
)


def test_nested_table_hoisted_after_outer(make_hwpx):
    """셀 안 중첩표는 평탄화하지 않고 바깥 표 뒤에 별도 표로 낸다."""
    md = to_markdown(make_hwpx(NESTED_WITH_TEXT), cell_br=True)
    rows = [ln for ln in md.splitlines() if ln.startswith("|")]
    assert rows[0] == "| [별표4] 자격기준 |"
    assert "| 지원유형 | 자격기준 |" in rows
    assert "| 제1유형 | 가능한 사람 |" in rows
    assert md.index("[별표4]") < md.index("| 지원유형 |")
    assert "지원유형<br>" not in md


def _arrow_line(width, height, head="NORMAL", tail="ARROW"):
    return (
        "<hp:p><hp:run><hp:line>"
        f'<hp:orgSz width="{width}" height="{height}"/>'
        f'<hp:lineShape headStyle="{head}" tailStyle="{tail}"/>'
        "</hp:line></hp:run></hp:p>"
    )


ARROW_TABLE = (
    "<hp:p><hp:run><hp:tbl>"
    "<hp:tr>" + tc(0, 0, "심한장애") + _cell(1, 0, _arrow_line(2830, 1)) + tc(2, 0, "중증장애") + "</hp:tr>"
    "<hp:tr>" + tc(0, 1, "판단") + _cell(1, 1, _arrow_line(1, 1200)) + tc(2, 1, "결과") + "</hp:tr>"
    "<hp:tr>" + tc(0, 2, "선") + _cell(1, 2, _arrow_line(2000, 1, tail="NORMAL")) + tc(2, 2, "없음") + "</hp:tr>"
    "</hp:tbl></hp:run></hp:p>"
)


def test_arrow_shape_cell_rendered_as_arrow(make_hwpx):
    """텍스트 없는 셀의 화살표 선 도형은 방향에 따라 →/↓, 화살촉 없는 선은 빈 칸."""
    rows = [ln for ln in to_markdown(make_hwpx(ARROW_TABLE)).splitlines() if ln.startswith("|")]
    assert rows[0] == "| 심한장애 | → | 중증장애 |"
    assert rows[2] == "| 판단 | ↓ | 결과 |"
    assert rows[3] == "| 선 |  | 없음 |"


def test_merge_fill_vertical_only(make_hwpx):
    """merge_fill='vertical': rowSpan 칸만 채우고 colSpan 칸은 비운다(9/7 결정 2)."""
    md = to_markdown(make_hwpx(MERGED_TABLE + ROWSPAN_TABLE), merge_fill="vertical")
    rows = [ln for ln in md.splitlines() if ln.startswith("|")]
    assert rows[0] == "| 헤더 |  |"
    assert rows[5] == "| 좌 | 우하 |"


def test_cli_merge_fill_vertical(make_hwpx, capsys):
    code = main([str(make_hwpx(ROWSPAN_TABLE)), "--stdout", "--merge-fill-vertical"])
    assert code == 0
    assert "| 좌 | 우하 |" in capsys.readouterr().out


# 첫 행의 두 칸이 모두 rowSpan=2인 표: 둘째 행은 전부 병합 연속이라 정보가 없다.
ALL_CONTINUATION_TABLE = (
    "<hp:p><hp:run><hp:tbl>"
    "<hp:tr>" + tc(0, 0, "사안발생", rowspan=2) + tc(1, 0, "신고", rowspan=2) + "</hp:tr>"
    "<hp:tr></hp:tr>"
    "<hp:tr>" + tc(0, 2, "↓") + tc(1, 2, "") + "</hp:tr>"
    "</hp:tbl></hp:run></hp:p>"
)


def test_all_continuation_row_dropped(make_hwpx):
    """모든 칸이 세로 병합 연속인 행은 지운다(절차표 단계 행이 두 번씩 나오던 3차 검수 회귀, 0.3.1)."""
    filled = [ln for ln in to_markdown(make_hwpx(ALL_CONTINUATION_TABLE), merge_fill="vertical").splitlines() if ln.startswith("|")]
    assert filled == ["| 사안발생 | 신고 |", "| --- | --- |", "| ↓ |  |"]
    plain = [ln for ln in to_markdown(make_hwpx(ALL_CONTINUATION_TABLE)).splitlines() if ln.startswith("|")]
    assert plain == ["| 사안발생 | 신고 |", "| --- | --- |", "| ↓ |  |"]
    # 레이아웃용 빈 열(빈 시작 칸)이 함께 있어도 새 값이 없는 행은 지운다(단위학교 절차표 실측)
    body = (
        "<hp:p><hp:run><hp:tbl>"
        "<hp:tr>" + tc(0, 0, "사안발생", rowspan=2) + tc(1, 0, "신고", rowspan=2) + tc(2, 0, "") + "</hp:tr>"
        "<hp:tr>" + tc(2, 1, "") + "</hp:tr>"
        "<hp:tr>" + tc(0, 2, "↓") + tc(1, 2, "") + tc(2, 2, "") + "</hp:tr>"
        "</hp:tbl></hp:run></hp:p>"
    )
    pruned = [ln for ln in to_markdown(make_hwpx(body), merge_fill="vertical", prune_empty=True).splitlines() if ln.startswith("|")]
    assert pruned == ["| 사안발생 | 신고 |", "| --- | --- |", "| ↓ |  |"]
    # 한 칸이라도 새 값이 있는 행은 남는다(ROWSPAN_TABLE 둘째 행 「우하」)
    kept = [ln for ln in to_markdown(make_hwpx(ROWSPAN_TABLE), merge_fill="vertical").splitlines() if ln.startswith("|")]
    assert kept[2] == "| 좌 | 우하 |"


def _sliver_table(sliver):
    """칸 경계가 어긋나 높이 ``sliver``짜리 행(1행)이 생긴 표. K.4의 내용 칸이 그 행에서 먼저 시작한다."""
    def c(col, row, text, h, rs=1):
        return tc(col, row, text, rowspan=rs).replace("</hp:tc>", f'<hp:cellSz width="1000" height="{h}"/></hp:tc>')
    return (
        "<hp:p><hp:run><hp:tbl>"
        "<hp:tr>" + c(0, 0, "수업 실행", 3000 + sliver, 2) + c(1, 0, "보조기기", 3000) + "</hp:tr>"
        "<hp:tr>" + c(1, 1, "인력 확충", 2000 + sliver, 2) + "</hp:tr>"
        "<hp:tr>" + c(0, 2, "수업 평가", 2000) + "</hp:tr>"
        "</hp:tbl></hp:run></hp:p>"
    )


def test_sliver_row_dropped_when_filled(make_hwpx):
    """글자가 들어갈 수 없는 높이의 행은 칸 경계가 어긋난 자국이라 지운다(위 행과 아래 행이 섞인 가짜 행, 0.5.2)."""
    def rows(sliver, **kw):
        return [ln for ln in to_markdown(make_hwpx(_sliver_table(sliver)), **kw).splitlines() if ln.startswith("|")]
    want = ["| 수업 실행 | 보조기기 |", "| --- | --- |", "| 수업 평가 | 인력 확충 |"]
    for sliver in (1, 100):
        assert rows(sliver, merge_fill="vertical") == want
        assert rows(sliver, merge_fill=True) == want
    # 높이가 있는 행은 칸이 실제로 어긋나게 겹친 것이라 남긴다
    assert "| 수업 실행 | 인력 확충 |" in rows(1223, merge_fill="vertical")
    # 채우지 않을 때 지우면 시작 칸의 글을 잃으므로 그대로 둔다
    assert "|  | 인력 확충 |" in rows(1)
    # 높이 정보가 없으면 판단하지 않는다
    nosz = re.sub(r"<hp:cellSz[^>]*/>", "", _sliver_table(1))
    assert "| 수업 실행 | 인력 확충 |" in to_markdown(make_hwpx(nosz), merge_fill="vertical")


SPARSE_TABLE = (
    "<hp:p><hp:run><hp:tbl>"
    "<hp:tr>" + tc(0, 0, "") + tc(1, 0, "제목") + tc(2, 0, "") + "</hp:tr>"
    "<hp:tr>" + tc(0, 1, "") + tc(1, 1, "내용") + tc(2, 1, "") + "</hp:tr>"
    "<hp:tr>" + tc(0, 2, "") + tc(1, 2, "") + tc(2, 2, "") + "</hp:tr>"
    "</hp:tbl></hp:run></hp:p>"
)


def test_prune_empty_rows_and_columns(make_hwpx):
    """prune_empty: 전부 빈 행·열을 지운다(참고 박스가 5열 표로 나오던 회귀)."""
    default = [ln for ln in to_markdown(make_hwpx(SPARSE_TABLE)).splitlines() if ln.startswith("|")]
    pruned = [ln for ln in to_markdown(make_hwpx(SPARSE_TABLE), prune_empty=True).splitlines() if ln.startswith("|")]
    assert default[0] == "|  | 제목 |  |"
    assert pruned == ["| 제목 |", "| --- |", "| 내용 |"]


def test_cli_prune_empty(make_hwpx, capsys):
    code = main([str(make_hwpx(SPARSE_TABLE)), "--stdout", "--prune-empty"])
    assert code == 0
    assert "| 제목 |\n| --- |\n| 내용 |" in capsys.readouterr().out


def _captioned(tbl_xml, text):
    return tbl_xml.replace("<hp:tbl>", f'<hp:tbl><hp:caption side="BOTTOM"><hp:subList><hp:p><hp:run><hp:t>{text}</hp:t></hp:run></hp:p></hp:subList></hp:caption>', 1)


def test_wrapper_inner_table_caption_kept(make_hwpx):
    """래퍼를 벗겨도 안쪽 표의 캡션은 남아야 한다(리뷰 P2)."""
    body = (
        "<hp:p><hp:run><hp:tbl>"
        "<hp:tr>" + _cell(0, 0, "<hp:p><hp:run>" + _captioned(INNER_TABLE, "[표 1] 직무 도식") + "</hp:run></hp:p>") + "</hp:tr>"
        "</hp:tbl></hp:run></hp:p>"
    )
    md = to_markdown(make_hwpx(body))
    assert "[표 1] 직무 도식" in md
    assert md.index("| 책무 | 과업 |") < md.index("[표 1] 직무 도식")


def test_hoisted_table_caption_kept(make_hwpx):
    """호이스팅된 중첩표의 캡션은 그 표 뒤에 붙어야 한다(리뷰 P2)."""
    inner = _captioned(
        "<hp:tbl><hp:tr>" + tc(0, 0, "지원유형") + tc(1, 0, "자격기준") + "</hp:tr></hp:tbl>", "[표 2] 자격기준")
    body = (
        "<hp:p><hp:run><hp:tbl>"
        "<hp:tr>" + _cell(0, 0, "<hp:p><hp:run><hp:t>[별표4]</hp:t></hp:run></hp:p><hp:p><hp:run>" + inner + "</hp:run></hp:p>") + "</hp:tr>"
        "</hp:tbl></hp:run></hp:p>"
    )
    md = to_markdown(make_hwpx(body))
    assert "[표 2] 자격기준" in md
    assert md.index("| 지원유형 | 자격기준 |") < md.index("[표 2] 자격기준")


# --------------------------------------------------------------------------
# 밑줄(hh:underline) 보존 (#3): 옵트인 underline=True / CLI --underline
# --------------------------------------------------------------------------
def ul_header(*charprs):
    """charPr (id, 밑줄 type) 목록으로 header.xml을 만든다."""
    body = "".join(
        f'<hh:charPr id="{cid}" height="1000">'
        f'<hh:underline type="{utype}" shape="SOLID" color="#000000"/>'
        "</hh:charPr>"
        for cid, utype in charprs
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head">'
        f'<hh:refList><hh:charProperties itemCnt="{len(charprs)}">{body}'
        "</hh:charProperties></hh:refList></hh:head>"
    )


# 0: 밑줄 없음, 1: 밑줄(BOTTOM), 2: 명시적 NONE
UL_HEADER = ul_header((0, "NONE"), (1, "BOTTOM"), (2, "NONE"))


def run(cid, text):
    return f'<hp:run charPrIDRef="{cid}"><hp:t>{text}</hp:t></hp:run>'


# 이슈 #3 재현: 공백뿐인 밑줄 run이 기입용 빈칸이다.
BLANK_P = (
    "<hp:p>"
    + run(0, "계약 기간은 ")
    + run(1, "      ")
    + run(0, "년 ")
    + run(1, "      ")
    + run(0, "월까지로 한다.")
    + "</hp:p>"
)

# 본문 중간의 밑줄 구간(서식 경계로 두 run에 나뉨)
SPAN_P = (
    "<hp:p>"
    + run(0, "(A) ")
    + run(1, "밑줄 친")
    + run(1, " 부분")
    + run(0, " 중에서 고르시오.")
    + "</hp:p>"
)

BLANK_EXPECTED = "계약 기간은 " + "\\_" * 6 + "년 " + "\\_" * 6 + "월까지로 한다."


def test_underline_default_unchanged(make_hwpx):
    path = make_hwpx(BLANK_P + SPAN_P, header_xml=UL_HEADER)
    res = convert(path)
    assert "<u>" not in res.markdown and "\\_" not in res.markdown
    assert "계약 기간은 년 월까지로 한다." in res.markdown
    assert res.warnings == []


def test_underline_blank_run_preserved(make_hwpx):
    md = to_markdown(make_hwpx(BLANK_P, header_xml=UL_HEADER), underline=True)
    assert md == BLANK_EXPECTED


def test_underline_span_wrapped_and_merged(make_hwpx):
    md = to_markdown(make_hwpx(SPAN_P, header_xml=UL_HEADER), underline=True)
    assert md == "(A) <u>밑줄 친 부분</u> 중에서 고르시오."


def test_underline_adjacent_runs_merge(make_hwpx):
    body = "<hp:p>" + run(0, "앞 ") + run(1, "밑줄") + run(1, "친") + run(0, " 뒤") + "</hp:p>"
    md = to_markdown(make_hwpx(body, header_xml=UL_HEADER), underline=True)
    assert md == "앞 <u>밑줄친</u> 뒤"


def test_underline_type_none_not_wrapped(make_hwpx):
    body = "<hp:p>" + run(2, "보통") + run(2, "   ") + run(0, "글") + "</hp:p>"
    md = to_markdown(make_hwpx(body, header_xml=UL_HEADER), underline=True)
    assert md == "보통 글"


def test_underline_in_table_cell(make_hwpx):
    cell = (
        "<hp:tc>"
        '<hp:cellAddr colAddr="0" rowAddr="0"/>'
        '<hp:cellSpan colSpan="1" rowSpan="1"/>'
        "<hp:subList><hp:p>" + run(0, "성명 ") + run(1, "    ") + run(1, "강조") + "</hp:p></hp:subList>"
        "</hp:tc>"
    )
    body = f"<hp:p><hp:run><hp:tbl><hp:tr>{cell}</hp:tr></hp:tbl></hp:run></hp:p>"
    md = to_markdown(make_hwpx(body, header_xml=UL_HEADER), underline=True)
    assert "| 성명 " + "\\_" * 4 + "<u>강조</u> |" in md


def test_underline_in_drawtext(make_hwpx):
    body = (
        "<hp:p><hp:run charPrIDRef=\"0\"><hp:rect><hp:drawText><hp:subList>"
        "<hp:p>" + run(1, "글상자 밑줄") + "</hp:p>"
        "</hp:subList></hp:drawText></hp:rect></hp:run></hp:p>"
    )
    md = to_markdown(make_hwpx(body, header_xml=UL_HEADER), underline=True)
    assert md == "<u>글상자 밑줄</u>"


def test_underline_without_header_is_noop(make_hwpx):
    res = convert(make_hwpx(BLANK_P), underline=True)
    assert res.markdown == "계약 기간은 년 월까지로 한다."
    assert res.warnings == []


def test_underline_recall_unaffected(make_hwpx):
    res = convert(make_hwpx(BLANK_P + SPAN_P, header_xml=UL_HEADER), underline=True)
    assert res.recall == 1.0 and res.char_recall == 1.0
    assert res.warnings == []


def test_underline_single_space_between_spans_is_word_space(make_hwpx):
    body = "<hp:p>" + run(1, "중요") + run(1, " ") + run(1, "내용") + run(0, " 확인") + "</hp:p>"
    md = to_markdown(make_hwpx(body, header_xml=UL_HEADER), underline=True)
    assert md == "<u>중요 내용</u> 확인"


def test_underline_label_then_blank_in_one_group(make_hwpx):
    body = "<hp:p>" + run(1, "성명") + run(1, "    ") + run(0, " (서명)") + "</hp:p>"
    md = to_markdown(make_hwpx(body, header_xml=UL_HEADER), underline=True)
    assert md == "<u>성명</u>" + "\\_" * 4 + " (서명)"


def test_underline_multiple_t_in_one_run(make_hwpx):
    body = '<hp:p><hp:run charPrIDRef="1"><hp:t>계약 </hp:t><hp:t>기간</hp:t></hp:run></hp:p>'
    md = to_markdown(make_hwpx(body, header_xml=UL_HEADER), underline=True)
    assert md == "<u>계약 기간</u>"


def test_default_keeps_literal_u_tags_in_text(make_hwpx):
    """원문에 태그 모양 글자가 있어도 기본값은 0.4.1처럼 그대로 낸다."""
    path = make_hwpx(p("태그 &lt;/u&gt;&lt;u&gt; 예시"), header_xml=UL_HEADER)
    res = convert(path)
    assert res.markdown == "태그 </u><u> 예시"
    assert res.warnings == []


def test_underline_in_caption(make_hwpx):
    body = (
        "<hp:p><hp:run><hp:tbl>"
        '<hp:caption side="TOP"><hp:subList><hp:p>' + run(0, "표 ") + run(1, "제목") + "</hp:p></hp:subList></hp:caption>"
        + "<hp:tr>" + tc(0, 0, "칸") + "</hp:tr>"
        "</hp:tbl></hp:run></hp:p>"
    )
    md = to_markdown(make_hwpx(body, header_xml=UL_HEADER), underline=True)
    assert md.splitlines()[0] == "표 <u>제목</u>"


def test_underline_with_cell_br(make_hwpx):
    cell = (
        "<hp:tc>"
        '<hp:cellAddr colAddr="0" rowAddr="0"/>'
        '<hp:cellSpan colSpan="1" rowSpan="1"/>'
        "<hp:subList><hp:p>" + run(1, "첫째") + "</hp:p><hp:p>" + run(1, "   ") + "</hp:p></hp:subList>"
        "</hp:tc>"
    )
    body = f"<hp:p><hp:run><hp:tbl><hp:tr>{cell}</hp:tr></hp:tbl></hp:run></hp:p>"
    md = to_markdown(make_hwpx(body, header_xml=UL_HEADER), underline=True, cell_br=True)
    assert "| <u>첫째</u><br>" + "\\_" * 3 + " |" in md


def test_underline_header_with_nul_recovered(make_hwpx):
    header = UL_HEADER.replace("<hh:refList>", "<hh:refList>\x00")
    md = to_markdown(make_hwpx(BLANK_P, header_xml=header), underline=True)
    assert md == BLANK_EXPECTED


def test_underline_broken_header_warns(make_hwpx):
    res = convert(make_hwpx(BLANK_P, header_xml="<hh:head"), underline=True)
    assert res.markdown == "계약 기간은 년 월까지로 한다."
    assert any("header.xml" in w for w in res.warnings)


def test_underline_blank_split_by_control_kept(make_hwpx):
    """누름틀 등 컨트롤로 한 run의 공백이 <hp:t> 여럿에 나뉘어도 run 단위로 빈칸을 판정한다."""
    body = (
        "<hp:p>" + run(1, "성명")
        + '<hp:run charPrIDRef="1"><hp:t> </hp:t><hp:ctrl><hp:fieldBegin type="CLICK_HERE"/></hp:ctrl>'
        "<hp:t>  </hp:t><hp:ctrl><hp:fieldEnd/></hp:ctrl><hp:t> </hp:t></hp:run>"
        + "</hp:p>"
    )
    res = convert(make_hwpx(body, header_xml=UL_HEADER), underline=True)
    assert res.markdown == "<u>성명</u>" + "\\_" * 4
    assert res.warnings == []


def test_underline_with_merge_fill_and_prune(make_hwpx):
    rows = (
        "<hp:tr>" + tc(0, 0, "머리", rowspan=2) + tc(1, 0, "값") + "</hp:tr>"
        "<hp:tr>" + tc(1, 1, "둘") + "</hp:tr>"
    ).replace("<hp:run><hp:t>머리", '<hp:run charPrIDRef="1"><hp:t>머리')
    body = f"<hp:p><hp:run><hp:tbl>{rows}</hp:tbl></hp:run></hp:p>"
    md = to_markdown(make_hwpx(body, header_xml=UL_HEADER), underline=True,
                     merge_fill=True, prune_empty=True)
    lines = md.strip().splitlines()
    assert lines[0] == "| <u>머리</u> | 값 |"
    assert lines[2] == "| <u>머리</u> | 둘 |"


def test_underline_guard_fires_in_convert(make_hwpx, monkeypatch):
    """렌더 경로가 밑줄 표기를 잃으면 convert 결과에 경고가 담긴다."""
    import hwpx_tomd.core as core

    def lossy_join(buf):  # 밑줄 조각을 평문으로 잇는 망가진 렌더 경로
        return " ".join("".join(x if isinstance(x, str) else x[0] for x in buf).split())

    monkeypatch.setattr(core, "_join_buf", lossy_join)
    res = convert(make_hwpx(BLANK_P + SPAN_P, header_xml=UL_HEADER), underline=True)
    assert any("밑줄 표시가 렌더링 중 누락" in w for w in res.warnings)


def test_underline_guard_fires_on_loss():
    src = [["밑줄 친"], ["      "]]
    assert _underline_loss(src, "(A) <u>밑줄 친</u> " + "\\_" * 6) is None
    assert "밑줄" in _underline_loss(src, "(A) 밑줄 친 " + "\\_" * 6)
    assert "빈칸" in _underline_loss(src, "(A) <u>밑줄 친</u>")
    assert _underline_loss([], "본문") is None


def test_cli_underline(make_hwpx, capsys):
    code = main([str(make_hwpx(BLANK_P, header_xml=UL_HEADER)), "--stdout", "--underline"])
    assert code == 0
    assert capsys.readouterr().out.strip() == BLANK_EXPECTED


# --------------------------------------------------------------------------
# 단어 recall은 원본도 문단 단위로 run을 이어 센다 (#4)
# --------------------------------------------------------------------------
RUN_SPLIT_P = "<hp:p>" + run(0, "학교") + run(1, "에서 공부한다") + "</hp:p>"


def test_word_recall_run_boundary_default(make_hwpx):
    res = convert(make_hwpx(RUN_SPLIT_P, header_xml=UL_HEADER))
    assert res.recall == 1.0
    assert res.warnings == []


def test_word_recall_run_boundary_underline(make_hwpx):
    res = convert(make_hwpx(RUN_SPLIT_P, header_xml=UL_HEADER), underline=True)
    assert "<u>" in res.markdown
    assert res.recall == 1.0
    assert res.warnings == []


def test_word_recall_run_boundary_underline_across_runs(make_hwpx):
    body = "<hp:p>" + run(0, "학교") + run(1, "에서") + run(1, "도 공부") + "</hp:p>"
    res = convert(make_hwpx(body, header_xml=UL_HEADER), underline=True)
    assert res.recall == 1.0
    assert res.warnings == []


def test_word_recall_literal_u_tag_not_stripped_by_default(make_hwpx):
    body = "<hp:p>" + run(0, "학교&lt;u&gt;에서") + "</hp:p>"
    res = convert(make_hwpx(body))
    assert res.recall == 1.0


def test_word_recall_paragraph_boundary_not_joined(make_hwpx):
    body = "<hp:p>" + run(0, "학교") + "</hp:p><hp:p>" + run(1, "에서") + "</hp:p>"
    res = convert(make_hwpx(body, header_xml=UL_HEADER))
    assert res.recall == 1.0
    # 문단 경계는 이어 붙이지 않으므로 원본 단어 집합도 둘로 센다.
    assert {"학교", "에서"} <= set(res.markdown.split())


# 원본은 잇는데 출력은 줄을 끊거나 글자를 끼우는 경우는 원본도 같게 센다.
EMPTY_TBL = (
    '<hp:run><hp:tbl><hp:tr><hp:tc><hp:cellAddr colAddr="0" rowAddr="0"/>'
    '<hp:cellSpan colSpan="1" rowSpan="1"/><hp:subList><hp:p><hp:run/></hp:p>'
    "</hp:subList></hp:tc></hp:tr></hp:tbl></hp:run>"
)
PIC = '<hp:run><hp:pic><hp:img binaryItemIDRef="image1"/></hp:pic></hp:run>'


def test_word_recall_inline_table_breaks_words(make_hwpx):
    body = "<hp:p>" + run(0, "학교") + EMPTY_TBL + run(0, "에서") + "</hp:p>"
    res = convert(make_hwpx(body))
    assert res.recall == 1.0
    assert res.warnings == []


def test_word_recall_picture_reference_breaks_words(make_hwpx, tmp_path):
    body = "<hp:p>" + run(0, "학교") + PIC + run(0, "에서") + "</hp:p>"
    path = make_hwpx(body, bindata={"image1.jpg": b"x"})
    res = convert(path, image_dir=str(tmp_path / "img"))
    assert res.recall == 1.0
    assert not any("recall" in w for w in res.warnings)


def test_word_recall_picture_without_reference_keeps_joining(make_hwpx):
    body = "<hp:p>" + run(0, "학교") + PIC + run(0, "에서") + "</hp:p>"
    res = convert(make_hwpx(body, bindata={"image1.jpg": b"x"}))
    assert res.recall == 1.0


def test_word_recall_autonum_letters_inserted(make_hwpx):
    body = (
        "<hp:p>" + run(0, "제")
        + '<hp:run><hp:ctrl><hp:autoNum num="3" numType="PICTURE"/></hp:ctrl></hp:run>'
        + run(0, "장") + "</hp:p>"
    )
    res = convert(make_hwpx(body))
    assert "제3장" in res.markdown
    assert res.recall == 1.0


def _note(tag, num, text):
    return (
        f'<hp:ctrl><hp:{tag} number="{num}" suffixChar=")"><hp:subList><hp:p><hp:run><hp:ctrl>'
        f'<hp:autoNum num="{num}" numType="{tag.upper()}"/></hp:ctrl><hp:t> {text}</hp:t></hp:run></hp:p></hp:subList></hp:{tag}></hp:ctrl>'
    )


def test_note_does_not_break_sentence(make_hwpx):
    """각주·미주 글이 문장 중간에 끼어들지 않고, 자리에는 번호를, 글은 문단 뒤에 둔다(0.5.3)."""
    para = ("<hp:p><hp:run><hp:t>곽민지(2014)</hp:t>" + _note("footNote", 2, "곽민지. (2014). 직무분석.")
            + "<hp:t>는 분석했음. 김경민(2022)</hp:t>" + _note("endNote", 3, "김경민. (2022). 워크숍.")
            + "<hp:t>은 도출했음.</hp:t></hp:run></hp:p>")
    lines = [ln for ln in to_markdown(make_hwpx(para)).splitlines() if ln]
    assert lines == ["곽민지(2014)2)는 분석했음. 김경민(2022)3)은 도출했음.",
                     "2) 곽민지. (2014). 직무분석.", "3) 김경민. (2022). 워크숍."]


@pytest.mark.parametrize("tag", ["footNote", "endNote"])
@pytest.mark.parametrize("attrs, mark", [
    ('suffixChar="41"', "1)"), ('prefixChar="47928" suffixChar="65289"', "문1）"), ('suffixChar="0"', "1"), ('suffixChar="."', "1."),
], ids=["code", "prefix", "zero", "literal"])
def test_note_mark_from_char_codes(make_hwpx, tag, attrs, mark):
    """한컴은 각주·미주 번호의 앞뒤 글자를 글자 번호로 저장한다(41은 「)」). hwp2hwpx는 글자 그대로 적는다."""
    note = _note(tag, 1, "출처").replace('suffixChar=")"', attrs)
    lines = to_markdown(make_hwpx("<hp:p><hp:run><hp:t>본문</hp:t>" + note + "<hp:t>이다.</hp:t></hp:run></hp:p>")).splitlines()
    assert [ln for ln in lines if ln] == [f"본문{mark}이다.", f"{mark} 출처"]


def test_note_in_cell(make_hwpx):
    cell = tc(0, 0, "앞").replace("<hp:t>앞</hp:t>", "<hp:t>앞</hp:t>" + _note("footNote", 1, "출처") + "<hp:t>뒤</hp:t>")
    md = to_markdown(make_hwpx("<hp:p><hp:run><hp:tbl><hp:tr>" + cell + "</hp:tr></hp:tbl></hp:run></hp:p>"), cell_br=True)
    assert "| 앞1)뒤<br>1) 출처 |" in md
