"""hwpx_tomd.core - HWPX를 Markdown으로 변환하는 순수 파서 엔진.

이 모듈은 부작용이 없다. 파일을 쓰거나 ``print``/``sys.exit``를 호출하지
않으며, 값(문자열, :class:`ConversionResult`)만 반환하고 오류는 예외로 알린다.
CLI 출력·종료 코드 변환은 :mod:`hwpx_tomd.cli`가 담당한다.

엔진은 2026-06-05 실측 디버깅으로 확인·수정된 세 결함을 모두 처리한다.
이 결함들은 회귀가 잦으므로 각 함수 주석에 근거를 남겨 둔다.

  1. ``<hp:t>`` tail 손실: ``t_elem.text``만 읽으면 내부 ``<hp:tab>``/
     ``<hp:lineBreak>`` 뒤 tail 텍스트(객관식 선택지 등)를 잃는다.
     :func:`t_full_text`가 ``itertext``로 전체를 수집한다.
  2. 글상자(drawText) 본문 누락: 최상위 문단의 직속 run/t와 표만 보면
     글상자 내부 본문을 통째로 누락한다. :func:`render_block_lines`가
     reading order로 재귀 순회한다.
  3. 표 병합(rowSpan/colSpan) 무시: span은 ``cellAddr``가 아니라 별도
     ``<hp:cellSpan>``에 있다. :func:`get_cell_span`이 올바른 위치에서 읽고
     :func:`render_table_md`가 ``cellAddr``/``cellSpan`` 그리드로 배치한다.
"""

from __future__ import annotations

import os
import posixpath
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Union

try:
    from lxml import etree
except (ImportError, OSError):
    from xml.etree import ElementTree as etree

    # 알 수 없는 인코딩은 LookupError, 미지원 다중 바이트 인코딩은 ValueError다.
    _XML_PARSE_ERROR = (etree.ParseError, LookupError, ValueError)
    _XML_PARSER_OPTIONS = {}
else:
    _XML_PARSE_ERROR = etree.XMLSyntaxError
    # ElementTree와 같이 메타 노드를 제외하고 그 앞뒤의 본문 텍스트는 잇는다.
    _XML_PARSER_OPTIONS = {"remove_comments": True, "remove_pis": True}

__all__ = [
    "NS",
    "ENCRYPTION_HINT",
    "RECALL_WARN_THRESHOLD",
    "HwpxError",
    "HwpxEncryptedError",
    "HwpxParseError",
    "ConversionResult",
    "convert",
    "to_markdown",
]

PathLike = Union[str, Path]


# HWPX(OWPML) 네임스페이스
NS = {
    "hp": "http://www.hancom.co.kr/hwpml/2011/paragraph",
    "hs": "http://www.hancom.co.kr/hwpml/2011/section",
    "hc": "http://www.hancom.co.kr/hwpml/2011/core",
    "hh": "http://www.hancom.co.kr/hwpml/2011/head",
    "ha": "http://www.hancom.co.kr/hwpml/2011/app",
    "config": "urn:oasis:names:tc:opendocument:xmlns:config:1.0",
}

# XML 1.0 Char 프로덕션에서 배제된 제어문자(탭 0x09·개행 0x0A·복귀 0x0D 제외).
# hwp2hwpx 변환본이 하이퍼링크 Command 값에 NUL 패딩을 남기는 사례가 있어,
# 파싱 실패 시 이 바이트만 제거하고 재시도한다.
_ILLEGAL_XML_BYTES = re.compile(rb"[\x00-\x08\x0B\x0C\x0E-\x1F]")

ENCRYPTION_HINT = (
    "이 HWPX 파일은 암호화되어 있습니다 (AES-256-CBC).\n"
    "XML 직접 파싱으로 처리할 수 없으므로 한컴 COM으로 암호를 먼저 제거해야 합니다.\n"
    "\n"
    "해결: 한컴오피스가 설치된 Windows에서 아래 스크립트로 복호화하세요.\n"
    "  hwp = win32.gencache.EnsureDispatch('HWPFrame.HwpObject')\n"
    "  hwp.Open(abs_in, 'HWPX', 'password:<비밀번호>')\n"
    "  act = hwp.CreateAction('FilePasswordChange')\n"
    "  pset = act.CreateSet(); act.GetDefault(pset)\n"
    "  pset.SetItem('String', ''); pset.SetItem('Ask', 0)\n"
    "  pset.SetItem('ReadString', ''); pset.SetItem('WriteString', '')\n"
    "  pset.SetItem('RWAsk', 0); act.Execute(pset)\n"
    "  hwp.SaveAs(abs_out, 'HWPX', ''); hwp.Quit()"
)

# 변환 후 원본 대비 단어 recall이 이 값 미만이면 경고한다(조용한 누락 방지).
RECALL_WARN_THRESHOLD = 0.95

# 단어 경계 추출: 영문 3글자 이상 또는 한글 2글자 이상.
_WORD_RE = re.compile(r"[A-Za-z]{3,}|[가-힣]{2,}")

# 내용 글자(한글·영문·숫자) 단위. 단어 recall(_WORD_RE)은 집합 기준이라 같은
# 단어의 반복 손실을 못 보고 1~2글자·숫자도 세지 않는다. 글자 멀티셋 recall은
# 이 맹점(반복·숫자·짧은 토큰 손실)까지 잡아낸다.
_CHAR_RE = re.compile(r"[가-힣A-Za-z0-9]")

# '둘러싸인 영숫자' 유니코드 블록(U+2460~U+24FF): ①②③ 같은 객관식 선택지
# 마커가 여기 속한다. 단어 recall이 세지 않는 시험 핵심 토큰이므로, 원본
# ``<hp:t>``에 있던 마커가 출력에서 하나라도 줄면(표 병합·중첩 렌더링 사고 등)
# 임계값과 무관하게 정확히 경고한다. 33개 실문서에서 손실 0으로 오탐 없음 확인.
_MARKER_RE = re.compile(r"[①-⓿]")

# underline=True일 때 밑줄 구간 표기. 내용은 <u>…</u>(GFM이 렌더하는 HTML), 기입용 빈칸은
# 공백 정규화에 지워지지 않도록 같은 길이의 이스케이프 밑줄(\_)로 바꾼다.
_UL_BLANK = "\\_"
_UL_SPAN_RE = re.compile(r"<u>(.*?)</u>")

# 글머리 기호의 사용자 정의 영역 글자(U+F000 + Wingdings 코드) → 모양이 같거나 가장 가까운 일반 글자.
# 그대로 내면 글꼴이 없는 곳에서 보이지 않고 화면 낭독기도 읽지 못한다. 표에 없는 글자는 「•」로 낸다.
_PRIVATE_BULLETS = {0xF000 + code: char for code, char in {
    0x45: "☜", 0x46: "☞", 0x6C: "●", 0x6D: "❍", 0x6E: "■", 0x6F: "□", 0x70: "□", 0x71: "❑", 0x72: "❒",
    0x73: "◆", 0x74: "◆", 0x75: "◆", 0x76: "❖", 0x77: "◆", 0x78: "☒", 0x9E: "·", 0x9F: "•", 0xA0: "▪",
    0xA1: "○", 0xA2: "○", 0xA3: "○", 0xA4: "⊙", 0xA5: "◎", 0xA6: "❍", 0xA7: "▪", 0xA8: "□", 0xAA: "✦",
    0xAB: "★", 0xAC: "✶", 0xAE: "✹", 0xAF: "✵", 0xD8: "➢", 0xDC: "➲", 0xE0: "→", 0xE8: "➔", 0xF0: "⇨",
    0xFB: "✗", 0xFC: "✓", 0xFD: "☒", 0xFE: "☑",
}.items()}
_DEFAULT_BULLET = "•"

# 렌더링하는 동안 글머리 기호 앞에 두는 문단 번호. NUL은 XML에 올 수 없어 원문과 겹치지 않는다.
_BULLET_TAG_RE = re.compile("\x00(\\d+)\x00")


def _format_ul_group(items: "list[str]") -> str:
    """연속된 밑줄 조각(서식 경계로 나뉜 run들의 텍스트)을 한 번에 Markdown 표기로 바꾼다.

    그룹 전체가 공백이면 기입용 빈칸이라 공백 수만큼 ``\\_``로 낸다. 내용이 있으면 공백뿐인
    조각 중 두 칸 이상만 빈칸으로 보고(「성명」 뒤의 기입란), 한 칸짜리는 밑줄 문구 사이의
    단어 공백으로 둔다(「중요 내용」). 나머지는 ``<u>…</u>`` 하나로 감싸고 앞뒤 공백은 태그 밖에 둔다.
    """
    joined = "".join(items)
    if not joined.strip():
        return _UL_BLANK * len(joined)
    out: list[str] = []
    seg: list[str] = []

    def close():
        s = "".join(seg)
        seg.clear()
        core = s.strip()
        if not core:
            out.append(s)
            return
        lead = s[: len(s) - len(s.lstrip())]
        trail = s[len(s.rstrip()):]
        out.append(f"{lead}<u>{core}</u>{trail}")

    for it in items:
        if len(it) >= 2 and not it.strip():
            close()
            out.append(_UL_BLANK * len(it))
        else:
            seg.append(it)
    close()
    return "".join(out)


def _join_buf(buf: list) -> str:
    """문단 버퍼를 원문 그대로 잇고 공백을 정규화한다.

    밑줄 조각은 ``(텍스트, run 식별자)``로 들어 있고, 연속된 것끼리 모아 :func:`_format_ul_group`으로
    한 번만 표기한다. 한 run이 누름틀 등 컨트롤로 ``<hp:t>`` 여러 개에 나뉘어도 빈칸 판정은 run
    단위로 하도록 같은 run의 조각은 먼저 잇는다. 원문 글자는 치환하지 않으므로
    ``underline=False``이면 종전과 같다.
    """
    out: list[str] = []
    group: list[str] = []
    last_run = None
    for x in buf:
        if isinstance(x, tuple):
            if group and x[1] == last_run:
                group[-1] += x[0]
            else:
                group.append(x[0])
            last_run = x[1]
        elif x:
            if group:
                out.append(_format_ul_group(group))
                group = []
            last_run = None
            out.append(x)
    if group:
        out.append(_format_ul_group(group))
    return " ".join("".join(out).split())


class HwpxError(Exception):
    """hwpx_tomd가 발생시키는 모든 오류의 기반 클래스."""


class HwpxEncryptedError(HwpxError):
    """HWPX가 암호화되어 있어 XML 직접 파싱이 불가능할 때 발생.

    메시지에 한컴 COM 복호화 안내(:data:`ENCRYPTION_HINT`)가 포함된다.
    """


class HwpxParseError(HwpxError):
    """HWPX가 올바른 zip이 아니거나 section XML을 찾을 수 없을 때 발생."""


@dataclass
class ConversionResult:
    """:func:`convert`의 반환값.

    Attributes:
        markdown: 변환된 Markdown 문자열.
        recall: 원본 ``<hp:t>`` 단어 집합 대비 출력 단어 recall(0.0~1.0).
            추출 가능한 단어가 없는 빈 문서는 1.0으로 본다.

            한계(중요): 이 값은 **section XML의 텍스트(``<hp:t>``) 기준**이다.
            따라서 그림(``<hp:pic>``) 안에 그래픽으로 박힌 텍스트(출판사 제목·
            도표·캡션 등)는 애초에 분모에 없어 recall이 1.0이어도 누락될 수
            있다. 이미지 내 텍스트는 OCR 영역이라 본 패키지(텍스트 추출)의
            범위를 벗어난다. 이 맹점은 :attr:`image_count`(>0이면 경고)로 보완한다.

            또 하나의 한계: 단어 **집합** 기준이라 같은 단어의 반복 손실이나
            숫자·1~2글자 토큰 손실을 못 본다. 이 맹점은 :attr:`char_recall`이
            보완한다.
        char_recall: 원본 ``<hp:t>`` 글자(한글·영문·숫자) **멀티셋** 대비 출력
            글자 recall(0.0~1.0). :attr:`recall`(단어 집합)이 구조적으로 못 보는
            손실(같은 단어 반복 누락, 숫자·짧은 토큰 누락)을 잡아내는 더 엄격한
            지표다. 출력이 원본 글자를 모두 포함하면 1.0. 빈 문서는 1.0.
        warnings: 단어/글자 recall이 임계값 미만이거나, 객관식 선택지 마커가
            누락되었거나, 본문에 이미지가 있을 때 등 사용자에게 알릴 경고 목록.
        image_count: 본문에 배치된 그림(``<hp:pic>``) 개수. >0이면 이미지 내
            텍스트가 누락되었을 수 있음을 알리는 경고가 :attr:`warnings`에 담긴다.
        extracted_images: image_dir 지정 시 실제 추출된 고유 이미지 파일 수(미지정 0).
        image_map: docparse inject() 호환 매핑. 키는 md 참조 문자열,
            값은 {image_id, file, ext, ocr_eligible, ko_alt}. 미지정 시 빈 dict.
    """

    markdown: str
    recall: float
    warnings: list[str] = field(default_factory=list)
    image_count: int = 0
    char_recall: float = 1.0
    extracted_images: int = 0
    image_map: dict[str, dict[str, object]] = field(default_factory=dict)


def localname(tag: str) -> str:
    """네임스페이스를 제거한 태그 로컬명을 반환."""
    return tag.split("}")[-1] if "}" in tag else tag


def t_full_text(t_elem) -> str:
    """``<hp:t>``의 전체 텍스트를 추출한다.

    핵심(결함 1): ``t_elem.text``만 읽으면 ``<hp:t>`` 내부의 ``<hp:tab>``/
    ``<hp:lineBreak>`` 등 자식 요소의 tail 텍스트를 통째로 잃는다(객관식 선택지
    ②③⑤가 tab.tail에 들어 있는 경우 등). ``itertext``로 전체를 모으되 tab/
    lineBreak는 공백으로 치환해 단어 경계를 보존한다.
    """
    parts = [t_elem.text or ""]
    for child in t_elem:
        if localname(child.tag) in ("tab", "lineBreak", "br"):
            parts.append(" ")
        else:
            parts.append("".join(child.itertext()))
        parts.append(child.tail or "")
    return "".join(parts)


def is_encrypted_hwpx(filepath: PathLike) -> bool:
    """HWPX가 AES 등으로 암호화되어 있는지 확인.

    ``META-INF/manifest.xml``의 encryption-data 존재 여부로 판단한다.
    암호화된 경우 ``Contents/section0.xml``이 암호문이라 XML 파싱이 실패한다.
    """
    try:
        with zipfile.ZipFile(filepath, "r") as zf:
            if "META-INF/manifest.xml" not in zf.namelist():
                return False
            manifest = zf.read("META-INF/manifest.xml")
            return b"encryption-data" in manifest
    except (zipfile.BadZipFile, KeyError, OSError):
        return False


def get_table_rows(table):
    """표에서 행(``hp:tr``) 목록을 반환."""
    return table.findall("hp:tr", NS)


def get_row_cells(row):
    """행에서 셀(``hp:tc``) 목록을 반환."""
    return row.findall("hp:tc", NS)


def get_cell_addr(cell):
    """셀의 ``cellAddr``에서 (colAddr, rowAddr) 논리 위치를 추출. 없으면 (None, None)."""
    addr = cell.find("hp:cellAddr", NS)
    if addr is None:
        return None, None
    return int(addr.get("colAddr", "0")), int(addr.get("rowAddr", "0"))


# 이보다 낮은 행(HWPUNIT, 1/100pt)에는 글자 한 줄이 들어갈 수 없다(2pt)
SLIVER_ROW_HEIGHT = 200


def get_cell_height(cell) -> "int | None":
    """셀의 높이(HWPUNIT). ``<hp:cellSz>``가 없으면 None."""
    sz = cell.find("hp:cellSz", NS)
    return int(sz.get("height")) if sz is not None and sz.get("height") else None


def sliver_rows(spans: "list[tuple[int, int, int | None, bool]]", row_count: int) -> "set[int]":
    """칸 경계가 미세하게 어긋나 생긴, 글자가 들어갈 수 없는 높이의 행 번호.

    ``spans``는 (시작 행, 걸친 행 수, 높이, 글이 있는지). 행 높이는 칸 높이를 잇대어 구하며, 구할 수 없으면
    판단하지 않는다. 지웠을 때 글이 있는 칸이 통째로 사라지는 행은 남긴다.
    """
    top = {0: 0}
    changed = True
    while changed:
        changed = False
        for r, rs, h, _ in spans:
            if h is None:
                continue
            if r in top and r + rs not in top:
                top[r + rs] = top[r] + h
                changed = True
            elif r + rs in top and r not in top:
                top[r] = top[r + rs] - h
                changed = True
    out: "set[int]" = set()
    for ri in range(row_count):
        if any(r == ri and rs == 1 for r, rs, _, _ in spans):
            continue
        if ri not in top or ri + 1 not in top or not 0 <= top[ri + 1] - top[ri] < SLIVER_ROW_HEIGHT:
            continue
        drop = out | {ri}
        if all(any(k not in drop for k in range(r, r + rs))
               for r, rs, _, has_text in spans if has_text and r <= ri < r + rs):
            out = drop
    return out


def get_cell_span(cell):
    """셀의 (rowSpan, colSpan)을 추출.

    주의(결함 3): span은 ``cellAddr``가 아니라 별도 ``<hp:cellSpan>`` 요소에
    있다. ``cellAddr``에는 colAddr/rowAddr(논리 위치)만 있다. ``cellAddr``에서
    span을 읽으면 항상 (1,1)을 반환해 모든 병합이 무시되고 표 정렬이 깨진다.
    """
    span = cell.find("hp:cellSpan", NS)
    if span is None:
        return 1, 1
    return int(span.get("rowSpan", "1")), int(span.get("colSpan", "1"))


def autonum_text(auto_num) -> str:
    """``<hp:autoNum num="3" numType="TABLE">``를 본문 글자로 푼다.

    HWP 캡션의 「<표 Ⅱ-3>」에서 번호 3은 텍스트가 아니라 자동 번호 필드다. 이 요소를
    건너뛰면 정본에 「<표 Ⅱ->」만 남는다(2026-09 2차 검수에서 최종보고서 237곳 실측).
    표·그림 번호만 풀고 각주·미주 글 앞의 번호(FOOTNOTE, ENDNOTE)는 :func:`note_lines`가 붙이므로 무시한다.
    """
    if (auto_num.get("numType") or "").upper() in ("FOOTNOTE", "ENDNOTE"):
        return ""
    num = auto_num.get("num") or ""
    fmt = auto_num.find("hp:autoNumFormat", NS)
    prefix = suffix = ""
    if fmt is not None:
        prefix = fmt.get("prefixChar") or ""
        suffix = fmt.get("suffixChar") or ""
    return f"{prefix}{num}{suffix}"


def _note_char(value: "str | None") -> str:
    """각주·미주 번호의 앞뒤 글자. 한컴은 글자 번호(``"41"`` = 「)」)로, hwp2hwpx는 글자 그대로 저장한다."""
    if not value or not value.isdecimal():
        return value or ""
    code = int(value)
    return chr(code) if code <= 0xFFFF and chr(code).isprintable() else ""


def note_mark(note) -> str:
    """각주·미주(``<hp:footNote number="1" suffixChar="41">``)의 본문 표시. 번호가 없으면 빈 문자열."""
    num = note.get("number") or ""
    return f"{_note_char(note.get('prefixChar'))}{num}{_note_char(note.get('suffixChar'))}" if num else ""


def note_lines(note, underline_ids=None, bullets=None) -> "list[str]":
    """각주·미주의 글. 첫 줄 앞에 본문 표시와 같은 번호를 붙인다."""
    body = render_cell_lines(note, underline_ids=underline_ids, bullets=bullets)
    mark = note_mark(note)
    return [f"{mark} {body[0]}", *body[1:]] if body and mark else body


def arrow_text(cell) -> str:
    """텍스트 없는 셀의 화살표 선 도형(``<hp:line>`` + ARROW 화살촉)을 →/↓로 옮긴다.

    흐름표의 화살표 칸은 글자가 아니라 선 도형이라 그냥 두면 빈 칸이 된다. 화살촉이
    없는 선(구분선)은 빈 칸 그대로. 방향은 ``orgSz``의 가로·세로 길이로 판정한다.
    """
    for ln in cell.iter():
        if localname(ln.tag) != "line":
            continue
        shape = ln.find("hp:lineShape", NS)
        if shape is None:
            continue
        styles = {(shape.get("headStyle") or "").upper(), (shape.get("tailStyle") or "").upper()}
        if not any(st.startswith("ARROW") for st in styles):
            continue
        size = ln.find("hp:orgSz", NS)
        w = int(size.get("width", "0")) if size is not None else 1
        h = int(size.get("height", "0")) if size is not None else 0
        return "→" if w >= h else "↓"
    return ""


def render_cell_lines(
    cell, hoisted: "list | None" = None, underline_ids: "frozenset[str] | None" = None,
    bullets: "dict | None" = None,
) -> list[str]:
    """표 셀 안의 텍스트를 문단별 라인 리스트로 추출(reading order 근사).

    글상자(drawText)까지 진입하고 tail 텍스트를 보존하며 자동 번호 필드를 글자로 푼다.
    중첩표(셀 안의 표)는 ``hoisted``가 주어지면 거기에 모아 두고(바깥 표 뒤에 별도 표로
    렌더), 없으면 종전대로 문단 경계를 지키며 평탄화한다. 텍스트가 전혀 없는 셀에
    화살표 선 도형만 있으면 화살표 글자 한 줄을 돌려준다. ``underline_ids``가 주어지면 그
    charPr을 참조하는 run을 밑줄 표기(:func:`_format_ul_group`)로 낸다. ``bullets``는
    :func:`_bullet_marks`의 결과이며, 글머리표 문단의 첫 글 앞에 기호를 붙인다.
    """
    lines: list[str] = []
    buf: list[str] = []
    notes: list[str] = []
    marks = [""]  # 지금 들어와 있는 문단들의 아직 내지 않은 글머리 기호. 글상자·중첩표의 문단이 겹쳐 스택
    ul: list = []  # 지금 들어와 있는 run들의 밑줄 run 식별자(아니면 None). 글상자 안 run이 겹칠 수 있어 스택

    def text_of(raw: str):
        return (raw, ul[-1]) if ul and ul[-1] is not None else raw

    def flush():
        if buf:
            s = _join_buf(buf)
            if s:
                lines.append(marks[-1] + s)
                marks[-1] = ""
            buf.clear()

    def rec(node):
        for child in node:
            tag = localname(child.tag)
            if tag == "p":
                flush()
                marks.append(bullets.get(child, "") if bullets else "")
                rec(child)
                flush()
                marks.pop()
            elif tag == "run" and underline_ids:
                ul.append(id(child) if child.get("charPrIDRef") in underline_ids else None)
                rec(child)
                ul.pop()
            elif tag == "t":
                buf.append(text_of(t_full_text(child)))
            elif tag == "autoNum":
                buf.append(text_of(autonum_text(child)))
            elif tag in ("footNote", "endNote"):
                # 글은 문단(칸) 뒤로 보낸다. 그 자리에 풀면 문장이 각주 글에서 끊긴다.
                buf.append(text_of(note_mark(child)))
                notes.extend(note_lines(child, underline_ids, bullets))
            elif tag == "tbl":
                flush()
                if hoisted is not None:
                    hoisted.append(child)
                else:
                    # 중첩표 평탄화: 셀·문단 경계를 지킨다(문단마다 한 줄). 모든 <hp:t>를
                    # 한 버퍼에 몰아넣으면 셀 경계가 사라져 「학습지도생활지도와」처럼 붙는다.
                    rec(child)
                flush()
            else:
                rec(child)

    rec(cell)
    flush()
    lines.extend(notes)
    if not lines:
        arrow = arrow_text(cell)
        if arrow:
            lines.append(arrow)
    return lines


def caption_lines(obj, underline_ids=None, bullets=None) -> "tuple[str | None, list[str]]":
    """표·그림 개체의 <hp:caption>(있으면) → (side, 캡션 줄 목록). 캡션은 본문이다."""
    for c in obj:
        if localname(c.tag) == "caption":
            return (c.get("side") or "BOTTOM").upper(), render_cell_lines(
                c, underline_ids=underline_ids, bullets=bullets)
    return None, []


def with_caption(md: str, obj, underline_ids=None, bullets=None) -> str:
    """표 Markdown 앞뒤에 그 표 자신의 캡션을 붙인다(side=TOP이면 앞, 그 밖은 뒤)."""
    side, caps = caption_lines(obj, underline_ids, bullets)
    if not caps:
        return md
    return "\n".join(caps + [md]) if side == "TOP" else "\n".join([md] + caps)


def unwrap_wrapper_table(tbl):
    """1×1 표의 유일한 셀 내용이 표 하나뿐이면 그 안쪽 표를 돌려준다(아니면 원래 표).

    HWP에서 표를 글상자처럼 배치하려고 1×1 표로 감싼 경우(직무 도식 등) 바깥 표를
    그대로 렌더하면 안쪽 표가 한 칸에 평탄화된다. 안쪽 표가 다시 래퍼면 반복해서 벗긴다.
    """
    while True:
        rows = get_table_rows(tbl)
        if len(rows) != 1:
            return tbl
        cells = get_row_cells(rows[0])
        if len(cells) != 1:
            return tbl
        cell = cells[0]
        inner = [e for e in cell.iter() if localname(e.tag) == "tbl"]
        if len(inner) != 1:
            return tbl
        inner_tbl = inner[0]
        inner_nodes = set(inner_tbl.iter())
        # 안쪽 표 밖의 텍스트가 있으면 래퍼가 아니다
        for t in cell.iter():
            if localname(t.tag) == "t" and t not in inner_nodes and t_full_text(t).strip():
                return tbl
        tbl = inner_tbl


MergeFill = Union[bool, str]


def _fill_all(merge_fill: MergeFill) -> bool:
    return merge_fill is True or merge_fill == "all"


def _fill_vertical(merge_fill: MergeFill) -> bool:
    return merge_fill == "vertical"


def prune_grid(grid: list[list[str]]) -> list[list[str]]:
    """모든 칸이 빈 행과 열을 지운다(레이아웃용 빈 칸이 5열 표를 만드는 회귀 대응)."""
    rows = [r for r in grid if any(c.strip() for c in r)]
    if not rows:
        return []
    keep = [ci for ci in range(len(rows[0])) if any(r[ci].strip() for r in rows)]
    return [[r[ci] for ci in keep] for r in rows]


def table_to_markdown(
    rows_data: list[list[tuple[str, int]]], merge_fill: MergeFill = False
) -> str:
    """행 순차 표 데이터([(텍스트, colSpan), ...])를 Markdown 표로 변환(폴백 경로).

    ``merge_fill=True``이면 가로 병합(colSpan)으로 덮인 칸을 빈 칸 대신 같은
    값으로 채운다(행 단위로 자족적인 표가 필요한 다운스트림용). 폴백 경로에는
    행 위치 정보가 없어 세로 병합(rowSpan)은 채우지 못한다.
    """
    if not rows_data:
        return ""

    max_cols = max(sum(cs for _, cs in row) for row in rows_data)
    if max_cols == 0:
        return ""

    lines = []
    for row_idx, row in enumerate(rows_data):
        expanded: list[str] = []
        for text, col_span in row:
            expanded.append(text)
            for _ in range(col_span - 1):
                expanded.append(text if _fill_all(merge_fill) else "")
        while len(expanded) < max_cols:
            expanded.append("")

        lines.append("| " + " | ".join(expanded[:max_cols]) + " |")
        if row_idx == 0:
            lines.append("| " + " | ".join(["---"] * max_cols) + " |")

    return "\n".join(lines)


def render_table_md(
    tbl, cell_br: bool = False, merge_fill: MergeFill = False, prune_empty: bool = False,
    underline_ids: "frozenset[str] | None" = None, bullets: "dict | None" = None,
) -> str:
    """표를 Markdown으로 변환한다.

    ``cellAddr``(colAddr/rowAddr) + ``cellSpan``(rowSpan/colSpan) 기반으로 셀을
    정확한 그리드 위치에 배치한다(결함 3 해결). 세로·가로 병합이 있어도 병합으로
    덮인 칸을 빈 칸으로 남겨 열 정렬을 유지한다(GFM은 병합 자체를 표현하지 못하므로
    텍스트는 시작 칸에 두고 나머지는 빈 칸으로 둔다). ``cellAddr``가 없으면 행 순차
    방식으로 폴백한다. 셀 텍스트는 :func:`render_cell_lines`로 추출한다
    (tail·글상자·중첩표 포함).

    ``merge_fill=True``이면 병합으로 덮인 칸을 빈 칸 대신 시작 칸과 같은 값으로
    채운다. 정보량은 같지만 모든 행이 자족적이 되어 LLM 입력·행 단위 파싱에
    유리하다(기본값 False는 GFM 정렬 보존을 우선). Upstage가 병합값을 스팬된 모든
    칸에 복제하는 동작과 동등해진다. ``merge_fill="vertical"``이면 세로 병합(rowSpan)만
    채우고 가로 병합(colSpan) 칸은 비운다(표 제목 행·유의사항 행이 열 수만큼 반복되지
    않게). ``prune_empty=True``이면 전부 빈 행·열을 지운다.

    1×1 래퍼 표는 안쪽 표로 바꿔 렌더하고, 셀 안 중첩표는 바깥 표 뒤에 별도 표로 낸다.
    """
    tbl = unwrap_wrapper_table(tbl)
    sep = "<br>" if cell_br else " "
    hoisted: list = []

    def cell_text(cell):
        return sep.join(render_cell_lines(cell, hoisted, underline_ids, bullets)).replace("|", "\\|")

    def with_hoisted(md: str) -> str:
        parts = [md] if md else []
        for inner in hoisted:
            inner_md = render_table_md(inner, cell_br=cell_br, merge_fill=merge_fill,
                                       prune_empty=prune_empty, underline_ids=underline_ids,
                                       bullets=bullets)
            if inner_md:
                parts.append(with_caption(inner_md, inner, underline_ids, bullets))  # 호이스팅된 표의 캡션도 함께
        return "\n\n".join(parts)

    cells = []
    spans = []
    max_r = max_c = 0
    use_grid = True
    for row in get_table_rows(tbl):
        for cell in get_row_cells(row):
            col, r = get_cell_addr(cell)
            if col is None or r is None:
                use_grid = False
                break
            rs, cs = get_cell_span(cell)
            text = cell_text(cell)
            cells.append((r, col, rs, cs, text))
            spans.append((r, rs, get_cell_height(cell), bool(text)))
            max_r = max(max_r, r + rs)
            max_c = max(max_c, col + cs)
        if not use_grid:
            break

    # 폴백: 위치 정보가 없으면 행 순차 방식(colSpan만 펼침)
    if not use_grid or max_r == 0 or max_c == 0:
        rows_data = []
        for row in get_table_rows(tbl):
            row_data = []
            for cell in get_row_cells(row):
                _, col_span = get_cell_span(cell)
                row_data.append((cell_text(cell), col_span))
            rows_data.append(row_data)
        return with_hoisted(table_to_markdown(rows_data, merge_fill=merge_fill))

    grid = [["" for _ in range(max_c)] for _ in range(max_r)]
    # 1단계: 시작 칸(anchor)에 값을 둔다(항상 정확).
    for (r, col, rs, cs, text) in cells:
        if 0 <= r < max_r and 0 <= col < max_c:
            grid[r][col] = text  # 병합으로 덮인 칸은 '' 유지 -> 정렬 보존
    anchor_empty = [[c == "" for c in row] for row in grid]  # 채우기 전 빈 칸(시작 칸이 비었거나 병합 연속)
    # 2단계: merge_fill이면 병합으로 덮인 빈 칸을 시작 칸 값으로 채운다.
    # vertical 모드는 같은 열(dc == 0)로 내려가는 세로 병합만 채운다.
    if _fill_all(merge_fill) or _fill_vertical(merge_fill):
        for (r, col, rs, cs, text) in cells:
            for dr in range(rs):
                for dc in range(cs):
                    if dc and _fill_vertical(merge_fill):
                        continue
                    rr, cc = r + dr, col + dc
                    if (dr or dc) and 0 <= rr < max_r and 0 <= cc < max_c \
                            and grid[rr][cc] == "":
                        grid[rr][cc] = text

    # 새 값이 하나도 없는 행 — 모든 칸이 위 행 세로 병합(rowSpan)의 연속이거나 빈 시작 칸이고 연속 칸이 하나라도
    # 있는 행 — 은 GFM에서 표현할 정보가 없다. merge_fill이면 위 행과 똑같은 행이, 아니면 빈 행이 됐다(절차표의
    # 단계 행이 두 번씩 나오던 문제, 0.3.1). 빈 시작 칸까지 보는 이유: 레이아웃용 빈 열이 함께 있으면 그 칸은
    # 연속이 아니라서 행이 살아남고, 그 열이 prune_empty로 지워진 뒤 똑같은 행만 남았다.
    continuation = [[False] * max_c for _ in range(max_r)]
    for (r, col, rs, cs, _text) in cells:
        for dr in range(1, rs):
            for dc in range(cs):
                if 0 <= r + dr < max_r and 0 <= col + dc < max_c:
                    continuation[r + dr][col + dc] = True
    # 칸 경계가 미세하게 어긋난 자리의 행은 채우고 나면 위 행과 아래 행의 글이 섞인 가짜 행이 된다. 채우지 않을 때는
    # 그 행에서 시작한 칸의 글이 다른 행에 없으므로 지우지 않는다.
    slivers = sliver_rows(spans, max_r) if _fill_all(merge_fill) or _fill_vertical(merge_fill) else set()
    grid = [row for ri, row in enumerate(grid)
            if ri not in slivers and not (any(continuation[ri]) and all(continuation[ri][ci] or anchor_empty[ri][ci] for ci in range(max_c)))]
    if prune_empty:
        grid = prune_grid(grid)
    lines = []
    for ri, row in enumerate(grid):
        lines.append("| " + " | ".join(row) + " |")
        if ri == 0:
            lines.append("| " + " | ".join(["---"] * len(row)) + " |")
    return with_hoisted("\n".join(lines))


def render_block_lines(
    para, cell_br: bool = False, merge_fill: MergeFill = False, image_ctx=None,
    prune_empty: bool = False, underline_ids: "frozenset[str] | None" = None,
    bullets: "dict | None" = None,
) -> list[str]:
    """최상위 문단을 reading order로 순회하며 라인 리스트를 생성한다.

    핵심(결함 2): 글상자(drawText) 내부 문단까지 진입하고 표는 Markdown으로
    렌더한다. 기존 구현은 최상위 p의 run>t 직속과 ``.//tbl``만 보아 글상자 내부
    본문을 통째로 누락했다(Workbook류 recall 17~33% -> 100%로 개선). 표 서브트리는
    재방문하지 않아 본문/표 텍스트 중복을 막는다.

    ``merge_fill``은 표 병합 칸 채우기 옵션으로 :func:`render_table_md`에 전달된다.
    ``underline_ids``는 밑줄 charPr id 집합, ``bullets``는 문단별 글머리 기호다
    (:func:`render_cell_lines`와 같은 방식).
    """
    lines: list[str] = []
    buf: list[str] = []
    notes: list[str] = []
    marks = [bullets.get(para, "") if bullets else ""]
    ul: list = []

    def text_of(raw: str):
        return (raw, ul[-1]) if ul and ul[-1] is not None else raw

    def flush():
        if buf:
            s = _join_buf(buf)
            if s:
                lines.append(marks[-1] + s)
                marks[-1] = ""
            buf.clear()

    def caption_of(obj):
        """개체의 캡션. 1×1 래퍼 표면 실제로 렌더되는 안쪽 표의 캡션까지 본다(래퍼·안쪽 둘 다 있으면 순서대로)."""
        side, caps = caption_lines(obj, underline_ids, bullets)
        if localname(obj.tag) == "tbl":
            inner = unwrap_wrapper_table(obj)
            if inner is not obj:
                iside, icaps = caption_lines(inner, underline_ids, bullets)
                if icaps:
                    side, caps = (side or iside), caps + icaps
        return side, caps

    def rec(node):
        for child in node:
            tag = localname(child.tag)
            if tag == "tbl":
                flush()
                md = render_table_md(child, cell_br=cell_br, merge_fill=merge_fill,
                                     prune_empty=prune_empty, underline_ids=underline_ids,
                                     bullets=bullets)
                side, caps = caption_of(child)
                if side == "TOP":
                    lines.extend(caps)
                if md:
                    lines.append("")
                    lines.append(md)
                    lines.append("")
                if side and side != "TOP":
                    lines.extend(caps)
            elif tag == "pic" and image_ctx is not None:
                idref = None
                for sub in child.iter():
                    if localname(sub.tag) == "img":
                        idref = sub.get("binaryItemIDRef")
                        break
                if idref:
                    ref = image_ctx.ref_for(idref)
                    if ref:
                        flush()
                        lines.append("")
                        lines.append(ref)
                        lines.append("")
                _, caps = caption_of(child)
                if caps:
                    flush()
                    lines.extend(caps)
            elif tag == "p":
                flush()
                marks.append(bullets.get(child, "") if bullets else "")
                rec(child)
                flush()
                marks.pop()
            elif tag == "run" and underline_ids:
                ul.append(id(child) if child.get("charPrIDRef") in underline_ids else None)
                rec(child)
                ul.pop()
            elif tag == "t":
                buf.append(text_of(t_full_text(child)))
            elif tag == "autoNum":
                buf.append(text_of(autonum_text(child)))
            elif tag in ("footNote", "endNote"):
                # 글은 문단(칸) 뒤로 보낸다. 그 자리에 풀면 문장이 각주 글에서 끊긴다.
                buf.append(text_of(note_mark(child)))
                notes.extend(note_lines(child, underline_ids, bullets))
            else:
                rec(child)

    rec(para)
    flush()
    lines.extend(notes)
    return lines


def _words(s: str) -> set[str]:
    return {w.lower() for w in _WORD_RE.findall(s)}


def _char_counts(s: str) -> "Counter[str]":
    """내용 글자(한글·영문·숫자) 멀티셋."""
    return Counter(_CHAR_RE.findall(s))


def _marker_counts(s: str) -> "Counter[str]":
    """둘러싸인 영숫자 마커(①②③ 등) 멀티셋."""
    return Counter(_MARKER_RE.findall(s))


def _multiset_recall(src: "Counter[str]", out: "Counter[str]") -> float:
    """``src`` 멀티셋이 ``out``에 얼마나 보존됐는지(0.0~1.0). src가 비면 1.0.

    matched = Σ min(src[c], out[c]); recall = matched / Σ src[c]. 즉 같은 글자가
    원본에 n번, 출력에 m번이면 min(n, m)만 보존으로 친다(반복 손실 감지).
    """
    total = sum(src.values())
    if not total:
        return 1.0
    matched = sum(min(n, out.get(c, 0)) for c, n in src.items())
    return matched / total


def _read_header(filepath: PathLike):
    """``Contents/header.xml``의 (root, 오류). header가 없으면 (None, None).

    꺼낼 수 없거나 불법 제어문자를 지우고도 파싱할 수 없으면 (None, 예외)를 돌려준다. 서식을 못 읽어도 본문 변환은 계속한다.
    """
    with zipfile.ZipFile(filepath, "r") as zf:
        if "Contents/header.xml" not in zf.namelist():
            return None, None
        try:
            raw = zf.read("Contents/header.xml")
        except Exception as exc:  # 손상된 자리에 따라 BadZipFile·zlib.error·RuntimeError·OSError 등이 난다
            return None, exc
    try:
        return _parse_section_xml(raw), None
    except _XML_PARSE_ERROR as exc:
        try:  # 본문과 같은 불법 제어문자 복구를 한 번 시도한다
            return _parse_section_xml(_ILLEGAL_XML_BYTES.sub(b"", raw)), None
        except _XML_PARSE_ERROR:
            return None, exc


def _underline_ids(head) -> "frozenset[str]":
    """밑줄(``<hh:underline type != NONE>``)이 걸린 charPr id 집합."""
    ids = set()
    for cp in head.iter():
        if localname(cp.tag) != "charPr" or cp.get("id") is None:
            continue
        for sub in cp:
            if localname(sub.tag) == "underline" and (sub.get("type") or "NONE").upper() != "NONE":
                ids.add(cp.get("id"))
    return frozenset(ids)


def _bullet_symbol(bullet, checked: bool) -> str:
    """``<hh:bullet>`` 정의의 기호. 그림 글머리표는 「•」, 체크된 확인란은 ``checkedChar``."""
    if bullet.get("useImage") == "1":
        return _DEFAULT_BULLET
    char = (bullet.get("char") or "").strip()
    if checked and any(sub.get("checkable") == "1" for sub in bullet):
        char = (bullet.get("checkedChar") or "").strip() or char
    # 사용자 정의 영역: U+E000~U+F8FF, U+F0000 이상
    return "".join(_PRIVATE_BULLETS.get(ord(c), _DEFAULT_BULLET)
                   if "\ue000" <= c <= "\uf8ff" or c >= "\U000f0000" else c for c in char)


def _bullet_symbols(head) -> "dict[str, str | None]":
    """글머리표가 걸린 paraPr id → 기호. 가리키는 정의가 없으면 None.

    한컴 저장본은 ``<hh:bullet>``의 id가 서로 달라 ``idRef``가 id를 가리킨다. hwp2hwpx 변환본은 id가 모두 1이고
    ``idRef``가 정의된 차례(1부터)를 가리키므로, id가 겹치면 차례로 찾는다.
    """
    defs = [el for el in head.iter() if localname(el.tag) == "bullet"]
    by_ref = {el.get("id"): el for el in defs}
    if len(by_ref) < len(defs):
        by_ref = {str(n): el for n, el in enumerate(defs, 1)}
    out: "dict[str, str | None]" = {}
    for pp in head.iter():
        if localname(pp.tag) != "paraPr" or pp.get("id") is None:
            continue
        for sub in pp:
            if localname(sub.tag) == "heading" and (sub.get("type") or "").upper() == "BULLET":
                bullet = by_ref.get(sub.get("idRef"))
                out[pp.get("id")] = None if bullet is None else _bullet_symbol(bullet, pp.get("checked") == "1")
    return out


def _has_own_text(node) -> bool:
    """문단 자신의 글(안쪽 문단의 글은 빼고)이 있는지."""
    for child in node:
        tag = localname(child.tag)
        if tag == "p":
            continue
        if tag == "t":
            found = bool(t_full_text(child).strip())
        elif tag == "autoNum":
            found = bool(autonum_text(child).strip())
        elif tag in ("footNote", "endNote"):
            found = bool(note_mark(child))
        else:
            found = _has_own_text(child)
        if found:
            return True
    return False


def _bullet_marks(roots, symbols: "dict[str, str | None]") -> "tuple[dict, dict[str, str], int]":
    """(문단 → 렌더러가 붙일 「번호 + 기호 + 공백」, 글이 있는 문단의 번호 → 기호, 정의를 찾지 못한 문단 수)."""
    marks: dict = {}
    expected: "dict[str, str]" = {}
    undefined = 0
    if not symbols:
        return marks, expected, undefined
    for root in roots:
        for para in root.iter():
            symbol = symbols.get(para.get("paraPrIDRef"), "") if localname(para.tag) == "p" else ""
            if symbol == "":
                continue
            has_text = _has_own_text(para)
            if symbol is None:
                undefined += has_text
                continue
            n = str(len(marks))
            marks[para] = f"\x00{n}\x00{symbol} "
            if has_text:
                expected[n] = symbol
    return marks, expected, undefined


def _bullet_warnings(expected: "dict[str, str]", undefined: int, markdown: str) -> "list[str]":
    """글머리표 보존 가드: 글이 있는 글머리표 문단의 기호가 출력에 없으면 경고 문구.

    recall 3종은 ``<hp:t>``만 세어 이 손실을 못 본다. 문단 번호로 세므로 병합 칸 채우기로 되풀이된 기호나 직접 친
    같은 기호가 손실을 가리지 않는다. ``markdown``은 번호를 지우기 전의 출력이다.
    """
    warnings = []
    found = set(_BULLET_TAG_RE.findall(markdown))
    lost = Counter(symbol for n, symbol in expected.items() if n not in found)
    if lost:
        detail = " ".join(f"{c}×{n}" for c, n in sorted(lost.items()))
        warnings.append(f"글머리표 기호가 렌더링 중 누락되었습니다: {detail}. 항목이 빠졌을 수 있으니 확인하세요.")
    if undefined:
        warnings.append(f"글머리표 정의를 찾지 못해 기호 없이 낸 문단이 {undefined}개 있습니다.")
    return warnings


def _underline_source(roots, underline_ids: "frozenset[str]") -> "list[list[str]]":
    """문단마다 연속된 밑줄 run(직속 ``<hp:t>`` 텍스트)의 그룹 목록. 가드의 기대값 계산용.

    텍스트 없는 보통 run(컨트롤만 담은 run 등)은 렌더러처럼 그룹을 끊지 않는다.
    """
    groups: list[list[str]] = []
    for root in roots:
        for para in root.iter():
            if localname(para.tag) != "p":
                continue
            group: list[str] = []
            for r in para:
                if localname(r.tag) != "run":
                    continue
                text = "".join(t_full_text(c) for c in r if localname(c.tag) == "t")
                if r.get("charPrIDRef") in underline_ids:
                    group.append(text)
                elif text and group:
                    groups.append(group)
                    group = []
            if group:
                groups.append(group)
    return [g for g in groups if "".join(g)]


def _underline_loss(src_groups: "list[list[str]]", markdown: str) -> "str | None":
    """밑줄 보존 가드: 원본 밑줄 그룹의 글자·빈칸이 출력의 밑줄 표기에서 줄었으면 경고 문구.

    원본 그룹을 :func:`_format_ul_group`으로 표기한 기대값과 출력을 비교한다. 내용 글자는
    ``<u>…</u>`` 안의 글자 멀티셋, 빈칸은 ``\\_`` 개수다. recall 3종은 공백과 표기를 세지 않아
    이 손실을 못 본다.
    """
    expected = "".join(_format_ul_group(g) for g in src_groups)
    src = _char_counts("".join(_UL_SPAN_RE.findall(expected)))
    out = _char_counts("".join(_UL_SPAN_RE.findall(markdown)))
    lost_chars = sum((src - out).values())
    lost_blanks = expected.count(_UL_BLANK) - markdown.count(_UL_BLANK)
    parts = []
    if lost_chars > 0:
        parts.append(f"밑줄 글자 {lost_chars}자")
    if lost_blanks > 0:
        parts.append(f"밑줄 빈칸 {lost_blanks}칸")
    if not parts:
        return None
    return (
        "밑줄 표시가 렌더링 중 누락되었습니다: " + ", ".join(parts)
        + ". 밑줄 구간이나 기입용 빈칸이 평문으로 바뀌었을 수 있으니 확인하세요."
    )


def count_images(roots) -> int:
    """section root들에서 본문에 배치된 그림(``<hp:pic>``) 개수를 센다.

    그림 안에 그래픽으로 박힌 텍스트(출판사 제목·도표·캡션 등)는 XML에 없어
    텍스트 추출로는 얻을 수 없다. self-recall은 ``<hp:t>`` 텍스트 기준이라 이
    누락을 감지하지 못하므로(맹점), 이미지 존재 자체를 세어 경고에 활용한다.
    배치되지 않은(참조 없는) BinData가 아니라 실제 본문에 놓인 그림만 센다.
    """
    return sum(
        1
        for root in roots
        for el in root.iter()
        if localname(el.tag) == "pic"
    )


_RASTER_EXTS = {"jpg", "jpeg", "png", "gif", "bmp", "tiff", "tif", "webp"}


def _ocr_eligible(ext: str) -> bool:
    """확장자가 OCR/Vision으로 읽을 수 있는 래스터 포맷이면 True (wmf/emf 등은 False)."""
    return ext.lstrip(".").lower() in _RASTER_EXTS


def _bindata_files(zf) -> dict[str, str]:
    """zip에서 binaryItemIDRef(=파일 stem) -> BinData zip 경로 매핑.

    실측상 본문 ``binaryItemIDRef="image1"``은 ``BinData/image1.jpg``의 stem과
    일치하므로 content.hpf 파싱 없이 namelist의 stem 매칭으로 충분하다.
    """
    out: dict[str, str] = {}
    for n in zf.namelist():
        parts = n.split("/")
        if len(parts) >= 2 and parts[-2].lower() == "bindata" and parts[-1]:
            stem = parts[-1].rsplit(".", 1)[0]
            out[stem] = n
    return out


class _ImageCtx:
    """이미지 참조 삽입용 컨텍스트. render 중 pic을 만나면 참조를 만들고 사용 id를 모은다."""

    def __init__(self, id_to_file: dict[str, str], prefix: str):
        self.id_to_file = id_to_file   # id -> "BinData/imageN.ext"
        self.prefix = prefix
        self.used: dict[str, str] = {}  # id -> "imageN.ext"(basename), 등장 순서 보존

    def ref_for(self, idref: str) -> "str | None":
        zippath = self.id_to_file.get(idref)
        if not zippath:
            return None
        fname = zippath.split("/")[-1]
        self.used.setdefault(idref, fname)
        return f"![image]({self.prefix}{fname})"


def _extract_used(filepath: PathLike, ctx: "_ImageCtx", image_dir: str) -> int:
    """ctx.used의 이미지를 image_dir로 추출한다(고유 파일만). 추출 수를 반환."""
    if not ctx.used:
        return 0
    os.makedirs(image_dir, exist_ok=True)
    n = 0
    with zipfile.ZipFile(filepath, "r") as zf:
        for idref, fname in ctx.used.items():
            zippath = ctx.id_to_file.get(idref)
            if not zippath:
                continue
            try:
                data = zf.read(zippath)
            except KeyError:
                continue
            with open(os.path.join(image_dir, fname), "wb") as fh:
                fh.write(data)
            n += 1
    return n


def _build_image_map(ctx: "_ImageCtx") -> dict[str, dict[str, object]]:
    """ctx.used -> docparse inject() 호환 매핑 dict."""
    out: dict[str, dict[str, object]] = {}
    for idref, fname in ctx.used.items():
        ext = fname.rsplit(".", 1)[-1] if "." in fname else ""
        rel = f"{ctx.prefix}{fname}"
        ref = f"![image]({rel})"
        out[ref] = {
            "image_id": idref,
            "file": rel,
            "ext": ext,
            "ocr_eligible": _ocr_eligible(ext),
            "ko_alt": None,
        }
    return out


def _parse_section_xml(raw: bytes):
    return etree.fromstring(raw, parser=etree.XMLParser(**_XML_PARSER_OPTIONS))


def _ordered_section_files(zf) -> list[str]:
    """content.hpf의 spine을 따르고, 순서 정보가 없을 때만 숫자로 정렬한다."""
    names = zf.namelist()
    sections = [name for name in names
                if "section" in name.lower() and name.endswith(".xml") and "Contents/" in name]

    def numeric_key(name):
        match = re.search(r"section(\d+)\.xml$", name, re.I)
        return (int(match[1]) if match else float("inf"), name)

    fallback = sorted(sections, key=numeric_key)
    if "Contents/content.hpf" not in names:
        return fallback
    try:
        package = _parse_section_xml(zf.read("Contents/content.hpf"))
    except _XML_PARSE_ERROR as exc:
        raise HwpxParseError(f"content.hpf 파싱에 실패했습니다: {exc}") from exc
    spines = [node for node in package if localname(node.tag) == "spine"]
    if not spines:
        return fallback
    if len(spines) != 1:
        raise HwpxParseError("content.hpf에 spine이 여러 개 있습니다")
    items = {}
    for manifest in package:
        if localname(manifest.tag) != "manifest":
            continue
        for item in manifest:
            if localname(item.tag) != "item":
                continue
            item_id = item.get("id")
            if not item_id or item_id in items:
                raise HwpxParseError("content.hpf manifest의 item id가 없거나 중복됩니다")
            items[item_id] = item.get("href")
    ordered = []
    for reference in spines[0]:
        if localname(reference.tag) != "itemref":
            continue
        item_id = reference.get("idref")
        href = items.get(item_id)
        if not href:
            raise HwpxParseError(f"content.hpf spine의 참조를 찾을 수 없습니다: {item_id}")
        target = posixpath.normpath(href)
        if target not in names:
            target = posixpath.normpath(posixpath.join("Contents", href))
        if target not in names:
            raise HwpxParseError(f"content.hpf spine의 파일을 찾을 수 없습니다: {target}")
        if target in sections:
            if target in ordered:
                raise HwpxParseError(f"content.hpf spine의 구역 참조가 중복됩니다: {target}")
            ordered.append(target)
    missing = set(sections) - set(ordered)
    if missing:
        raise HwpxParseError("content.hpf spine에 구역 참조가 없습니다: " + ", ".join(sorted(missing)))
    return ordered


def _read_section_roots(filepath: PathLike) -> "tuple[list, dict[str, int]]":
    """HWPX zip에서 ``Contents/sectionN.xml``들을 파싱해 root 리스트를 반환.

    hwp2hwpx 변환본은 하이퍼링크 필드의 ``<hp:stringParam name="Command">`` 값에
    HWP 바이너리의 NUL 패딩을 그대로 써 넣는 일이 있다. NUL을 비롯한
    :data:`_ILLEGAL_XML_BYTES` 대상 문자는 XML 1.0에서 이스케이프로도 표현할 수
    없어 XML 파서가 그 지점에서 파싱을 중단한다. 첫 파싱이 실패하면 그 바이트만
    제거하고 한 번 더 시도한다(정상 파일에는 비용이 들지 않는 실패 시 경로).

    Returns:
        (root 리스트, {section 파일명: 제거한 불법 바이트 수}) 튜플. 두 번째 값은
        제거가 실제로 일어난 section만 담으며 경고 생성에 쓰인다.

    Raises:
        HwpxEncryptedError: 파일이 암호화되어 있을 때.
        HwpxParseError: 올바른 zip이 아니거나 section XML이 없을 때, 또는
            불법 문자를 제거하고도 파싱되지 않을 때.
    """
    if is_encrypted_hwpx(filepath):
        raise HwpxEncryptedError(ENCRYPTION_HINT)

    try:
        with zipfile.ZipFile(filepath, "r") as zf:
            section_files = _ordered_section_files(zf)
            if not section_files:
                raise HwpxParseError(
                    "section XML 파일을 찾을 수 없습니다 (Contents/sectionN.xml). "
                    "올바른 HWPX 파일인지 확인하세요."
                )
            roots = []
            sanitized: dict[str, int] = {}
            for sf in section_files:
                raw = zf.read(sf)
                try:
                    roots.append(_parse_section_xml(raw))
                    continue
                except _XML_PARSE_ERROR as exc:
                    first_exc = exc

                # 불법 제어문자만 제거해 재시도. 대상 바이트는 XML 1.0 Char
                # 프로덕션에서 원천 배제된 코드포인트라 텍스트로서 의미가 없고,
                # UTF-8 다바이트 시퀀스의 구성 바이트(0x80~)와 겹치지 않으므로
                # 바이트 단위 제거가 안전하다(탭·개행·복귀는 합법이라 보존).
                cleaned = _ILLEGAL_XML_BYTES.sub(b"", raw)
                if cleaned != raw:
                    try:
                        roots.append(_parse_section_xml(cleaned))
                        sanitized[sf] = len(raw) - len(cleaned)
                        continue
                    except _XML_PARSE_ERROR as retry_exc:
                        # 제어문자 말고 다른 손상이 남은 경우. 첫 예외는 제거된
                        # 문자 위치를 가리켜 오도하므로 재시도 예외를 보고한다.
                        raise HwpxParseError(
                            f"section XML 파싱에 실패했습니다 ({sf}): XML 1.0 불법 "
                            f"제어문자를 제거하고 재시도했으나 여전히 손상되어 "
                            f"있습니다: {retry_exc}"
                        ) from retry_exc

                # zip은 정상이나 내부 section XML이 손상된 경우. 파서 예외가
                # 그대로 새어 나가지 않도록 HwpxParseError로 감싼다(모든 파싱
                # 실패는 HwpxError 한 계층으로 잡힌다는 계약 유지).
                raise HwpxParseError(
                    f"section XML 파싱에 실패했습니다 ({sf}): {first_exc}"
                ) from first_exc
            return roots, sanitized
    except zipfile.BadZipFile as exc:
        raise HwpxParseError(
            f"올바른 HWPX(zip) 파일이 아닙니다: {filepath}"
        ) from exc


def _render_roots(
    roots, cell_br: bool, merge_fill: MergeFill = False, image_ctx=None,
    prune_empty: bool = False, underline_ids: "frozenset[str] | None" = None,
    bullets: "dict | None" = None,
) -> tuple[str, set[str], str]:
    """section root들을 (Markdown 문자열, 원본 단어 집합, 원본 ``<hp:t>`` 텍스트)로 변환.

    세 번째 반환값(원본 텍스트)은 글자 멀티셋 recall과 마커 보존 가드 계산용이다.
    """
    all_lines: list[str] = []
    gt_words: set[str] = set()
    src_parts: list[str] = []
    for root in roots:
        # 단어 집합은 출력과 같은 단위로 센다: 같은 문단(가장 가까운 hp:p) 안의
        # run 텍스트를 이어 붙인 뒤 분할한다. 문단·표 셀 경계는 잇지 않는다(#4).
        parent = {c: p for p in root.iter() for c in p}

        def nearest_p(node):
            while node is not None and localname(node.tag) != "p":
                node = parent.get(node)
            return node

        para_key = None
        para_buf: list[str] = []

        def flush_words():
            nonlocal para_buf
            gt_words.update(_words("".join(para_buf)))
            para_buf = []

        def add(node, txt):
            nonlocal para_key
            key = nearest_p(parent.get(node))
            if key is not para_key:
                flush_words()
                para_key = key
            para_buf.append(txt)

        for node in root.iter():
            tag = localname(node.tag)
            if tag == "t":
                txt = t_full_text(node)
                src_parts.append(txt)
                add(node, txt)
            elif tag == "autoNum":
                # 렌더러가 본문에 내는 번호 글자(제3장의 3)를 같은 함수로 끼운다.
                add(node, autonum_text(node))
            elif tag == "tbl":
                # 인라인 표는 출력에서 줄을 끊는다.
                flush_words()
            elif tag == "pic" and image_ctx is not None:
                # 그림 참조가 실제로 출력될 때만 줄이 끊긴다.
                idref = next((sub.get("binaryItemIDRef") for sub in node.iter()
                              if localname(sub.tag) == "img"), None)
                if idref and image_ctx.id_to_file.get(idref):
                    flush_words()
        flush_words()
        for child in root:
            if localname(child.tag) == "p":
                all_lines += render_block_lines(
                    child, cell_br=cell_br, merge_fill=merge_fill,
                    image_ctx=image_ctx, prune_empty=prune_empty,
                    underline_ids=underline_ids, bullets=bullets,
                )

    # 연속 빈 줄 정리
    cleaned: list[str] = []
    prev_blank = False
    for line in all_lines:
        if line.strip() == "":
            if not prev_blank:
                cleaned.append("")
            prev_blank = True
        else:
            cleaned.append(line)
            prev_blank = False

    return "\n".join(cleaned), gt_words, " ".join(src_parts)


def convert(
    filepath: PathLike,
    *,
    cell_br: bool = False,
    merge_fill: MergeFill = False,
    recall_threshold: float = RECALL_WARN_THRESHOLD,
    image_dir: "str | None" = None,
    image_ref_prefix: str = "",
    prune_empty: bool = False,
    underline: bool = False,
) -> ConversionResult:
    """HWPX를 Markdown으로 변환하고 자가검증 결과를 함께 반환한다.

    reading order 재귀 순회로 글상자(drawText) 내부 본문까지 수집하고
    ``<hp:t>`` 내부 tail 텍스트(객관식 선택지 등)를 보존한다. 표는 Markdown으로
    변환하며 표 서브트리는 재방문하지 않는다. 문단 모양으로 넣은 글머리표는
    ``header.xml``에서 기호를 읽어 문단의 첫 글 앞에 붙인다. 변환 후 네 가지 자가검증을 수행한다:
    단어 집합 recall, 글자 멀티셋 recall(:attr:`ConversionResult.char_recall`),
    객관식 마커 보존 가드, 글머리표 보존 가드. 앞 둘은 ``recall_threshold`` 미만이면 경고를,
    두 가드는 마커나 기호가 하나라도 줄면(임계값 무관) 경고를 결과에 담는다.
    ``underline=True``이면 밑줄 보존 가드도 함께 수행한다.

    recall의 한계: 단어/글자 recall은 ``<hp:t>`` 텍스트 기준이라 그림
    (``<hp:pic>``) 안에 그래픽으로 박힌 텍스트는 감지하지 못한다(맹점). 이를
    보완하려고 본문 이미지 개수를 :attr:`ConversionResult.image_count`로 반환하고,
    이미지가 있으면 경고를 추가한다(이미지 내 텍스트는 OCR 영역이므로 본 패키지
    범위 밖). 또한 단어 집합 recall은 반복·숫자·짧은 토큰 손실을 못 보는데, 이는
    글자 멀티셋 recall(:attr:`ConversionResult.char_recall`)과 마커 가드가 메운다.

    Args:
        filepath: HWPX 파일 경로(str 또는 Path).
        cell_br: True이면 표 셀 내부 문단을 ``<br>``로 구분한다(긴 지문이 셀 안에
            있는 고사지·보고서에 권장).
        merge_fill: True이면 표 병합(rowSpan/colSpan)으로 덮인 칸을 빈 칸 대신
            시작 칸과 같은 값으로 채운다. 정보량은 같지만 모든 행이 자족적이 되어
            LLM 입력·행 단위 파싱에 유리하다(기본 False는 GFM 열 정렬 보존을 우선).
        recall_threshold: 이 값 미만이면 경고를 추가한다.
        image_dir: 이미지를 추출할 디렉터리 경로. 지정하면 BinData에서 사용된
            이미지 파일을 이 디렉터리에 쓰고 Markdown에 ``![image](...)`` 참조를
            삽입한다. None(기본)이면 이미지 추출 없이 현행 동작과 동일하다.
        image_ref_prefix: Markdown 참조와 image_map의 ``file`` 값 앞에 붙는 경로
            접두사. 예: ``"img/"`` -> ``![image](img/image1.jpg)``. 기본 빈 문자열.
        prune_empty: True이면 전부 빈 행·열을 표에서 지운다.
        underline: True이면 ``header.xml``에서 밑줄(``type != NONE``)이 걸린 글자 모양의
            run을 ``<u>…</u>``로 감싸고, 공백뿐인 밑줄 run(기입용 빈칸)은 같은 길이의
            ``\\_``로 낸다. 기본 False는 종전 출력과 같다(밑줄이 의미 없는 문서에서는
            태그가 잡음이 되므로 옵트인).

    Returns:
        :class:`ConversionResult` (markdown, recall, warnings, image_count,
        char_recall, extracted_images, image_map).

    Raises:
        HwpxEncryptedError: 파일이 암호화되어 있을 때.
        HwpxParseError: 올바른 HWPX zip이 아니거나 section XML이 없을 때.
    """
    roots, sanitized = _read_section_roots(filepath)
    underline_ids: "frozenset[str] | None" = None
    head, header_error = _read_header(filepath)
    if head is not None and underline:
        underline_ids = _underline_ids(head)
    bullets, expected_bullets, undefined_bullets = _bullet_marks(
        roots, _bullet_symbols(head) if head is not None else {})

    image_ctx = None
    if image_dir is not None:
        with zipfile.ZipFile(filepath, "r") as zf:
            id_to_file = _bindata_files(zf)
        image_ctx = _ImageCtx(id_to_file, image_ref_prefix)

    markdown, gt_words, src_text = _render_roots(
        roots, cell_br=cell_br, merge_fill=merge_fill, image_ctx=image_ctx,
        prune_empty=prune_empty, underline_ids=underline_ids, bullets=bullets,
    )
    bullet_warnings = _bullet_warnings(expected_bullets, undefined_bullets, markdown)
    markdown = _BULLET_TAG_RE.sub("", markdown)
    image_count = count_images(roots)

    extracted_images = 0
    image_map: dict = {}
    if image_ctx is not None:
        extracted_images = _extract_used(filepath, image_ctx, image_dir)
        image_map = _build_image_map(image_ctx)

    warnings: list[str] = []
    if sanitized:
        detail = ", ".join(f"{sf} {n}바이트" for sf, n in sorted(sanitized.items()))
        warnings.append(
            f"XML 1.0에서 허용되지 않는 제어문자를 제거하고 파싱했습니다({detail}). "
            "hwp2hwpx 변환본의 하이퍼링크 필드에 남은 NUL 패딩 등이 원인이며, "
            "제거된 문자는 텍스트로서 의미가 없어 본문 손실은 없습니다."
        )
    if gt_words:
        out_text = markdown
        if underline:
            # 밑줄 표기(<u> 태그, 빈칸 \\_)는 단어를 끊지 않도록 지우고 센다(원본은 이어 붙여 셈).
            out_text = re.sub(r"</?u>", "", out_text).replace("\\_", " ")
        out_words = _words(out_text)
        recall = len(gt_words & out_words) / len(gt_words)
        if recall < recall_threshold:
            missing = sorted(gt_words - out_words)[:20]
            warnings.append(
                f"원본 단어 recall {recall:.1%} (<{recall_threshold:.0%}): "
                f"일부 텍스트가 누락되었을 수 있습니다. 누락 의심 단어: {missing}"
            )
    else:
        # 추출 가능한 단어가 없는 문서(빈 문서 등)는 누락이 없으므로 1.0으로 본다.
        recall = 1.0

    # 글자 멀티셋 recall: 단어 집합 recall이 못 보는 반복·숫자·짧은 토큰 손실 감지.
    char_recall = _multiset_recall(_char_counts(src_text), _char_counts(markdown))
    if char_recall < recall_threshold:
        warnings.append(
            f"문자 recall {char_recall:.1%} (<{recall_threshold:.0%}): 반복 텍스트나 "
            "숫자·기호가 일부 누락되었을 수 있습니다(단어 recall이 못 보는 "
            "멀티셋·짧은 토큰 손실)."
        )

    # 마커 보존 가드: 원본<hp:t>에 있던 객관식 선택지 마커(①②③ 등)가 출력에서
    # 줄면 임계값과 무관하게 정확히 경고한다. 시험 문항 무결성에 치명적이며 단어/
    # 글자 recall로는 큰 문서에서 한두 개 손실이 임계값에 안 걸려 묻힐 수 있다.
    lost_markers = _marker_counts(src_text) - _marker_counts(markdown)
    if lost_markers:
        detail = " ".join(f"{m}×{n}" for m, n in sorted(lost_markers.items()))
        warnings.append(
            f"객관식 선택지 마커가 렌더링 중 누락되었습니다: {detail}. "
            "표 셀 병합·중첩 구조에서 마커가 빠졌을 수 있으니 확인하세요."
        )

    if header_error:
        warnings.append(f"header.xml을 읽지 못해 글머리표를 표시하지 못했습니다: {header_error}")
        if underline:
            warnings.append(f"header.xml을 읽지 못해 밑줄을 표시하지 못했습니다: {header_error}")
    warnings.extend(bullet_warnings)
    if underline_ids:
        ul_warning = _underline_loss(_underline_source(roots, underline_ids), markdown)
        if ul_warning:
            warnings.append(ul_warning)

    if image_count:
        if image_dir is not None:
            non_ocr = sum(
                1 for v in image_map.values() if not v["ocr_eligible"]
            )
            msg = (
                f"본문 이미지 {image_count}개 배치(고유 {extracted_images}개) "
                f"추출 완료. 그림 속 텍스트는 OCR 필요(이 패키지 범위 밖)."
            )
            if non_ocr:
                msg += f" 단 {non_ocr}개는 비래스터(WMF 등)라 OCR/Vision 부적합, 변환 필요."
            warnings.append(msg)
        else:
            warnings.append(
                f"본문에 이미지 {image_count}개가 있습니다. 이미지 안의 텍스트"
                "(제목·도표·캡션 등)는 추출되지 않으므로, 그래픽에 글자가 있으면 "
                "누락될 수 있습니다(self-recall은 XML 텍스트 기준이라 이를 감지하지 못함). "
                "이미지 파일이 필요하면 convert(image_dir=...)를 사용하세요."
            )

    return ConversionResult(
        markdown=markdown,
        recall=recall,
        warnings=warnings,
        image_count=image_count,
        char_recall=char_recall,
        extracted_images=extracted_images,
        image_map=image_map,
    )


def to_markdown(
    filepath: PathLike,
    *,
    cell_br: bool = False,
    merge_fill: MergeFill = False,
    image_dir: "str | None" = None,
    image_ref_prefix: str = "",
    prune_empty: bool = False,
    underline: bool = False,
) -> str:
    """HWPX를 Markdown 문자열로 변환한다(가장 간단한 진입점).

    자가검증 recall이나 경고, 이미지 개수가 필요하면 :func:`convert`를 사용한다.

    Args:
        filepath: HWPX 파일 경로(str 또는 Path).
        cell_br: True이면 표 셀 내부 문단을 ``<br>``로 구분한다.
        merge_fill: True이면 표 병합 칸을 시작 칸 값으로 채우고 ``"vertical"``이면
            세로 병합만 채운다(:func:`convert` 참조).
        prune_empty: True이면 전부 빈 행·열을 표에서 지운다.
        image_dir: 이미지를 추출할 디렉터리 경로. 지정하면 BinData에서 사용된
            이미지 파일을 이 디렉터리에 쓰고 Markdown에 ``![image](...)`` 참조를
            삽입한다. None(기본)이면 이미지 추출 없이 현행 동작과 동일하다.
        image_ref_prefix: Markdown 참조 경로 접두사(:func:`convert` 참조).
        underline: True이면 밑줄 구간을 ``<u>…</u>``로, 밑줄 빈칸을 ``\\_``로 낸다
            (:func:`convert` 참조).

    Raises:
        HwpxEncryptedError: 파일이 암호화되어 있을 때.
        HwpxParseError: 올바른 HWPX zip이 아니거나 section XML이 없을 때.
    """
    return convert(
        filepath,
        cell_br=cell_br,
        merge_fill=merge_fill,
        image_dir=image_dir,
        image_ref_prefix=image_ref_prefix,
        prune_empty=prune_empty,
        underline=underline,
    ).markdown
