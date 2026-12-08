"""原稿 (.docx) 本文の [n] 形式の引用を、Mendeley Cite の引用に置き換える。

Mendeley Cite は引用を次の 2 か所に保存している（実物の docx で確認した形式）:
  1. 本文: コンテンツコントロール (w:sdt)。w:tag の値が
     "MENDELEY_CITATION_v3_" + base64(引用 JSON)
  2. word/webextensions/webextension*.xml のプロパティ MENDELEY_CITATIONS
     （引用 JSON に citationTag を足したものの配列）
引用 JSON の citationItems[].itemData は CSL-JSON。ここに Ref_app の文献情報を入れる。
"""
import base64
import copy
import html
import json
import random
import re
import uuid
import zipfile

from lxml import etree

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
WE = "http://schemas.microsoft.com/office/webextensions/webextension/2010/11"
NS = {"w": W, "we": WE}
TAG_PREFIX = "MENDELEY_CITATION_v3_"
CITE_RE = re.compile(r"\[(\d+(?:\s*[-–,]\s*\d+)*)\]")
ID_NAMESPACE = uuid.UUID("6f2a6a52-3c1e-4d1e-9a51-0d6c1c6e2b11")  # Ref_app 用の固定値


def w(tag):
    return f"{{{W}}}{tag}"


def _plain(text):
    text = re.sub(r"<[^>]+>", "", str(text or ""))
    return " ".join(html.unescape(text).split())


def parse_numbers(inner):
    """'1–3, 5' → [1, 2, 3, 5]"""
    nums = []
    for part in inner.split(","):
        part = part.strip()
        m = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            nums.extend(range(a, b + 1))
        else:
            nums.append(int(part))
    return nums


def entry_id(entry):
    key = (entry.get("doi") or "").lower() or _plain(entry.get("title", "")).lower()
    return str(uuid.uuid5(ID_NAMESPACE, key))


def entry_to_item(entry):
    item_id = entry_id(entry)
    data = {"type": "article-journal", "id": item_id, "title": _plain(entry.get("title", ""))}
    authors = []
    for a in entry.get("authors", []):
        family, given = _plain(a.get("last", "")), _plain(a.get("first", ""))
        if family or given:
            authors.append({"family": family or given, "given": given if family else "",
                            "parse-names": False, "dropping-particle": "", "non-dropping-particle": ""})
    if authors:
        data["author"] = authors
    for key, src in (("container-title", "journal"), ("container-title-short", "short_journal"),
                     ("DOI", "doi"), ("volume", "vol")):
        val = _plain(entry.get(src, ""))
        if val:
            data[key] = val
    if entry.get("doi"):
        data["URL"] = f"https://doi.org/{entry['doi']}"
    p1, p2 = _plain(entry.get("page1", "")), _plain(entry.get("page2", ""))
    if p1 or p2:
        data["page"] = f"{p1}-{p2}" if p1 and p2 else (p1 or p2)
    year = _plain(entry.get("year", ""))
    if year.isdigit():
        data["issued"] = {"date-parts": [[int(year)]]}
    return {"id": item_id, "itemData": data, "isTemporary": False}


def make_citation(numbers, items, text):
    cit = {
        "citationID": f"MENDELEY_CITATION_{uuid.uuid4()}",
        "properties": {"noteIndex": 0},
        "isEdited": False,
        "manualOverride": {"isManuallyOverridden": False, "citeprocText": text, "manualOverrideText": ""},
        "citationItems": [copy.deepcopy(items[n - 1]) for n in numbers],
    }
    raw = json.dumps(cit, ensure_ascii=False, separators=(",", ":"))
    tag = TAG_PREFIX + base64.b64encode(raw.encode("utf-8")).decode("ascii")
    return cit, tag


def _run_text(run):
    return "".join(t.text or "" for t in run.findall("w:t", NS))


def _set_run_text(run, text):
    ts = run.findall("w:t", NS)
    for t in ts[1:]:
        run.remove(t)
    t = ts[0]
    t.text = text
    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")


def _plain_run(run):
    """テキストだけを持つ run か（タブ・改行・図などを含む run は分割しない）"""
    allowed = (w("rPr"), w("t"), w("lastRenderedPageBreak"))
    return all(child.tag in allowed for child in run) and run.find("w:t", NS) is not None


def _convert_paragraph(p, items, citations, problems):
    """段落内の [n] を sdt に置き換える。置き換えた数を返す。"""
    count = 0
    skip = 0  # 段落の先頭から数えて、変換できなかった引用の数（変換済みは run でなくなるので数に入らない）
    while True:
        runs = [c for c in p if c.tag == w("r")]
        pieces, pos = [], 0
        for r in runs:
            t = _run_text(r)
            pieces.append((pos, pos + len(t), r))
            pos += len(t)
        full = "".join(_run_text(r) for r in runs)
        m = None
        for i, cand in enumerate(CITE_RE.finditer(full)):
            if i < skip:
                continue
            covered = [x for x in pieces if x[0] < cand.end() and x[1] > cand.start()]
            numbers = parse_numbers(cand.group(1))
            bad = [n for n in numbers if not 1 <= n <= len(items)]
            if bad:
                problems.append(f"リストに無い番号 {bad}: {cand.group(0)}")
            elif not all(_plain_run(x[2]) for x in covered):
                problems.append(f"書式の都合で変換できない引用: {cand.group(0)}")
            else:
                m = cand
                break
            skip += 1
        if not m:
            return count
        covered = [x for x in pieces if x[0] < m.end() and x[1] > m.start()]
        first_start, first_run = covered[0][0], covered[0][2]
        last_start, last_run = covered[-1][0], covered[-1][2]
        # 引用の書式は "[" を含む run（周りの本文と同じ書式）に合わせる
        rpr = first_run.find("w:rPr", NS)

        before = _run_text(first_run)[: m.start() - first_start]
        after = _run_text(last_run)[m.end() - last_start:]
        anchor_index = p.index(first_run)
        if after:
            tail = copy.deepcopy(last_run)
            _set_run_text(tail, after)
            p.insert(p.index(last_run) + 1, tail)
        # 引用部分の run と、その間にある要素（校正記号など）を取り除く
        start_i, end_i = p.index(first_run), p.index(last_run)
        between = list(p)[start_i:end_i + 1]
        for el in between:
            if el.tag in (w("bookmarkStart"), w("bookmarkEnd")):
                continue  # ブックマークは残す
            p.remove(el)
        insert_at = anchor_index
        if before:
            head = copy.deepcopy(first_run)
            _set_run_text(head, before)
            p.insert(insert_at, head)
            insert_at += 1

        cit, tag = make_citation(numbers, items, m.group(0))
        sdt = etree.Element(w("sdt"))
        sdt_pr = etree.SubElement(sdt, w("sdtPr"))
        if rpr is not None:
            sdt_pr.append(copy.deepcopy(rpr))
        etree.SubElement(sdt_pr, w("tag")).set(w("val"), tag)
        etree.SubElement(sdt_pr, w("id")).set(w("val"), str(random.randint(-2**31, 2**31 - 1)))
        content = etree.SubElement(sdt, w("sdtContent"))
        r = etree.SubElement(content, w("r"))
        if rpr is not None:
            r.append(copy.deepcopy(rpr))
        t = etree.SubElement(r, w("t"))
        t.text = m.group(0)
        p.insert(insert_at, sdt)

        citations.append({**cit, "citationTag": tag})
        count += 1


def _norm_title(text):
    return re.sub(r"[^a-z0-9]", "", _plain(text).lower())


def _read_parts(docx):
    with zipfile.ZipFile(docx) as z:
        names = z.namelist()
        doc = etree.fromstring(z.read("word/document.xml"))
        we_name = next((n for n in names if re.fullmatch(r"word/webextensions/webextension\d*\.xml", n)
                        and b"MENDELEY" in z.read(n)), None)
        we_xml = etree.fromstring(z.read(we_name)) if we_name else None
    return doc, we_name, we_xml


def _write_parts(docx_in, docx_out, doc, we_name, we_xml):
    replaced = {
        "word/document.xml": etree.tostring(doc, xml_declaration=True, encoding="UTF-8", standalone=True),
        we_name: etree.tostring(we_xml, xml_declaration=True, encoding="UTF-8", standalone=True),
    }
    with zipfile.ZipFile(docx_in) as zin, zipfile.ZipFile(docx_out, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            zout.writestr(info, replaced.get(info.filename, zin.read(info.filename)))


def _citation_tags(doc):
    for tag in doc.iter(w("tag")):
        val = tag.get(w("val"), "")
        if val.startswith(TAG_PREFIX):
            yield tag, json.loads(base64.b64decode(val[len(TAG_PREFIX):]))


def _prop(we_xml, name):
    props = we_xml.find("we:properties", NS)
    prop = next((x for x in props.findall("we:property", NS) if x.get("name") == name), None)
    if prop is None:
        prop = etree.SubElement(props, f"{{{WE}}}property", name=name)
    return prop


def fix_style_id(we_xml):
    """引用スタイルの登録名が http:// だと Mendeley Cite が Sync error になる（実際の原稿で確認）。
    https:// に直したら True を返す。"""
    props = we_xml.find("we:properties", NS)
    prop = next((x for x in props.findall("we:property", NS) if x.get("name") == "MENDELEY_CITATIONS_STYLE"), None)
    if prop is None:
        return False
    try:
        style = json.loads(prop.get("value") or "")
    except ValueError:
        return False
    sid = style.get("id", "") if isinstance(style, dict) else ""
    if not sid.startswith("http://"):
        return False
    style["id"] = "https://" + sid[len("http://"):]
    prop.set("value", json.dumps(style, ensure_ascii=False, separators=(",", ":")))
    return True


class Library:
    """Mendeley Cite で文献を挿入した docx（ライブラリ用ファイル）から読んだ、ライブラリの文献。
    DOI（無ければタイトル）で引く。"""

    def __init__(self, library_docx):
        doc, _, _ = _read_parts(library_docx)
        self.items = {}
        for _tag, cit in _citation_tags(doc):
            for item in cit.get("citationItems", []):
                self.items[item["id"]] = item
        if not self.items:
            raise ValueError("ライブラリ用のファイルに Mendeley Cite の引用がありません。"
                             "Mendeley Cite で文献を挿入して保存したファイルを選んでください。")
        self.by_doi = {(it["itemData"].get("DOI") or "").lower(): it
                       for it in self.items.values() if it["itemData"].get("DOI")}
        self.by_title = {_norm_title(it["itemData"].get("title")): it for it in self.items.values()}

    def find(self, doi, title):
        it = self.by_doi.get((doi or "").lower()) or self.by_title.get(_norm_title(title))
        return copy.deepcopy(it) if it else None


def convert(docx_in, docx_out, entries, library_docx=None, stop_heading="References"):
    """docx_in の本文（stop_heading の段落より前）の [n] を Mendeley Cite の引用に変える。
    library_docx を渡すと、ライブラリにある文献はライブラリの ID と情報を使う。
    戻り値: {"count": 変換した引用の数, "linked": ライブラリとつないだ文献の数,
             "unlinked": ライブラリに無かった文献の番号, "style_fixed": bool, "problems": [...]}"""
    doc, we_name, we_xml = _read_parts(docx_in)
    if we_xml is None:
        raise ValueError("この Word ファイルでは Mendeley Cite がまだ使われていません。"
                         "Word で Mendeley Cite を開き、引用スタイルを選んで保存してから変換してください。")

    library = Library(library_docx) if library_docx else None
    items, unlinked = [], []
    for n, entry in enumerate(entries, 1):
        item = library.find(entry.get("doi"), entry.get("title")) if library else None
        if library and item is None:
            unlinked.append(n)
        items.append(item or entry_to_item(entry))

    body = doc.find("w:body", NS)
    citations, problems = [], []
    for p in body.iter(w("p")):
        text = "".join(t.text or "" for t in p.iter(w("t"))).strip()
        if text == stop_heading or text.startswith(stop_heading + " "):
            break
        if p.getparent().tag == w("sdtContent"):
            continue  # 既に Mendeley Cite の引用の中
        _convert_paragraph(p, items, citations, problems)

    # 古い引用データは捨てる
    _prop(we_xml, "MENDELEY_CITATIONS").set("value", json.dumps(citations, ensure_ascii=False, separators=(",", ":")))
    style_fixed = fix_style_id(we_xml)
    _write_parts(docx_in, docx_out, doc, we_name, we_xml)
    return {"count": len(citations), "linked": len(entries) - len(unlinked) if library else 0,
            "unlinked": unlinked, "style_fixed": style_fixed, "problems": problems}


def repair(docx_in, docx_out, library_docx=None):
    """Mendeley Cite を使っている原稿を直す。
    - 引用スタイルの登録名の http:// を https:// に直す
    - library_docx を渡すと、ライブラリに無い ID の文献を、DOI（無ければタイトル）が同じライブラリの文献に付け替える
    戻り値: {"linked": 付け替えた文献の数, "style_fixed": bool, "problems": [...]}"""
    doc, we_name, we_xml = _read_parts(docx_in)
    if we_xml is None:
        raise ValueError("この Word ファイルでは Mendeley Cite が使われていません。")
    linked, problems = 0, []
    if library_docx:
        library = Library(library_docx)
        new_by_id = {}
        for tag, cit in _citation_tags(doc):
            items = []
            for item in cit.get("citationItems", []):
                if item["id"] not in library.items:
                    data = item.get("itemData", {})
                    match = library.find(data.get("DOI"), data.get("title"))
                    if match:
                        item = match
                        linked += 1
                    else:
                        problems.append(f"ライブラリに見つからない文献: {_plain(data.get('title', ''))[:80]}")
                items.append(item)
            cit["citationItems"] = items
            raw = json.dumps(cit, ensure_ascii=False, separators=(",", ":"))
            new_tag = TAG_PREFIX + base64.b64encode(raw.encode("utf-8")).decode("ascii")
            tag.set(w("val"), new_tag)
            new_by_id[cit["citationID"]] = {**cit, "citationTag": new_tag}
        prop = _prop(we_xml, "MENDELEY_CITATIONS")
        stored = json.loads(prop.get("value") or "[]")
        stored = [new_by_id.get(c.get("citationID"), c) for c in stored]
        known = {c.get("citationID") for c in stored}
        stored += [c for cid, c in new_by_id.items() if cid not in known]
        prop.set("value", json.dumps(stored, ensure_ascii=False, separators=(",", ":")))
    style_fixed = fix_style_id(we_xml)
    _write_parts(docx_in, docx_out, doc, we_name, we_xml)
    return {"linked": linked, "style_fixed": style_fixed, "problems": sorted(set(problems))}


def describe(result):
    """convert / repair の結果を、利用者向けの文にする"""
    lines = []
    if "count" in result:
        lines.append(f"本文の {result['count']} か所の引用を、Mendeley Cite の引用に変換しました。")
    if result.get("linked"):
        lines.append(f"{result['linked']} 件の文献を、Mendeley のライブラリの文献とつなぎました。")
    if result.get("unlinked"):
        nums = ", ".join(str(n) for n in result["unlinked"])
        lines.append(f"ライブラリ用ファイルに無かった文献（リストの番号）: {nums}。"
                     "これらはライブラリとつながっていません。")
    if result.get("style_fixed"):
        lines.append("引用スタイルの登録名を http:// から https:// に直しました（Sync error の原因になるため）。")
    if result.get("problems"):
        lines.append("注意:\n" + "\n".join(result["problems"][:20]))
    if not lines:
        lines.append("直すところはありませんでした。")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    if args[:1] == ["repair"] and len(args) in (3, 4):
        print(describe(repair(args[1], args[2], args[3] if len(args) == 4 else None)))
    elif len(args) in (3, 4):
        with open(args[0], encoding="utf-8") as f:
            data = json.load(f)
        entries = data["entries"] if isinstance(data, dict) else data
        print(describe(convert(args[1], args[2], entries, args[3] if len(args) == 4 else None)))
    else:
        print("usage: python -m core.mendeley_converter <Ref_app のリスト> <原稿.docx> <出力.docx> [ライブラリ用.docx]")
        print("       python -m core.mendeley_converter repair <原稿.docx> <出力.docx> [ライブラリ用.docx]")
        sys.exit(1)
