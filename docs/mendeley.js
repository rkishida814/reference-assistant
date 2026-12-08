// core/mendeley_converter.py のブラウザ版移植
// 原稿 (.docx) 本文の [n] を、Ref_app の n 番目の文献を指す Mendeley Cite の引用に置き換える。
// Mendeley Cite は引用を次の 2 か所に保存している（実物の docx で確認した形式）:
//   1. 本文: コンテンツコントロール (w:sdt)。w:tag の値が "MENDELEY_CITATION_v3_" + base64(引用 JSON)
//   2. word/webextensions/webextension*.xml のプロパティ MENDELEY_CITATIONS（引用 JSON + citationTag の配列）
import { plain } from "./format.js?v=10";

const W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";
const WE = "http://schemas.microsoft.com/office/webextensions/webextension/2010/11";
const XML_NS = "http://www.w3.org/XML/1998/namespace";
const TAG_PREFIX = "MENDELEY_CITATION_v3_";
const CITE_RE = /\[(\d+(?:\s*[-–,]\s*\d+)*)\]/g;
const ID_NAMESPACE = "6f2a6a52-3c1e-4d1e-9a51-0d6c1c6e2b11"; // Python 版と同じ値（同じ文献に同じ ID を付ける）

export function parseNumbers(inner) {
  const nums = [];
  for (let part of inner.split(",")) {
    part = part.trim();
    const m = part.match(/^(\d+)\s*[-–]\s*(\d+)$/);
    if (m) for (let k = +m[1]; k <= +m[2]; k++) nums.push(k);
    else nums.push(+part);
  }
  return nums;
}

async function uuid5(namespace, name) {
  const ns = new Uint8Array(namespace.replace(/-/g, "").match(/../g).map((h) => parseInt(h, 16)));
  const nm = new TextEncoder().encode(name);
  const buf = new Uint8Array(ns.length + nm.length);
  buf.set(ns);
  buf.set(nm, ns.length);
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-1", buf)).slice(0, 16);
  hash[6] = (hash[6] & 0x0f) | 0x50;
  hash[8] = (hash[8] & 0x3f) | 0x80;
  const hex = [...hash].map((b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

async function entryToItem(entry) {
  const key = (entry.doi || "").toLowerCase() || plain(entry.title).toLowerCase();
  const id = await uuid5(ID_NAMESPACE, key);
  const data = { type: "article-journal", id, title: plain(entry.title) };
  const authors = [];
  for (const a of entry.authors || []) {
    const family = plain(a.last), given = plain(a.first);
    if (family || given) {
      authors.push({ family: family || given, given: family ? given : "", "parse-names": false, "dropping-particle": "", "non-dropping-particle": "" });
    }
  }
  if (authors.length) data.author = authors;
  for (const [k, src] of [["container-title", "journal"], ["container-title-short", "short_journal"], ["DOI", "doi"], ["volume", "vol"]]) {
    const v = plain(entry[src]);
    if (v) data[k] = v;
  }
  if (entry.doi) data.URL = `https://doi.org/${entry.doi}`;
  const p1 = plain(entry.page1), p2 = plain(entry.page2);
  if (p1 || p2) data.page = p1 && p2 ? `${p1}-${p2}` : p1 || p2;
  const year = plain(entry.year);
  if (/^\d+$/.test(year)) data.issued = { "date-parts": [[parseInt(year, 10)]] };
  return { id, itemData: data, isTemporary: false };
}

function toBase64Utf8(str) {
  const bytes = new TextEncoder().encode(str);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

function fromBase64Utf8(b64) {
  return new TextDecoder().decode(Uint8Array.from(atob(b64), (c) => c.charCodeAt(0)));
}

function makeCitation(numbers, items, text) {
  const cit = {
    citationID: `MENDELEY_CITATION_${crypto.randomUUID()}`,
    properties: { noteIndex: 0 },
    isEdited: false,
    manualOverride: { isManuallyOverridden: false, citeprocText: text, manualOverrideText: "" },
    citationItems: numbers.map((n) => structuredClone(items[n - 1])),
  };
  return { cit, tag: TAG_PREFIX + toBase64Utf8(JSON.stringify(cit)) };
}

const isW = (el, name) => el.namespaceURI === W && el.localName === name;
const childrenW = (el, name) => [...el.children].filter((c) => isW(c, name));
const runText = (run) => childrenW(run, "t").map((t) => t.textContent).join("");

function setRunText(run, text) {
  const ts = childrenW(run, "t");
  for (const t of ts.slice(1)) run.removeChild(t);
  ts[0].textContent = text;
  ts[0].setAttributeNS(XML_NS, "xml:space", "preserve");
}

// テキストだけを持つ run か（タブ・改行・図などを含む run は分割しない）
function plainRun(run) {
  return [...run.children].every((c) => isW(c, "rPr") || isW(c, "t") || isW(c, "lastRenderedPageBreak")) && childrenW(run, "t").length > 0;
}

async function convertParagraph(doc, p, items, citations, problems) {
  let skip = 0; // 段落の先頭から数えて、変換できなかった引用の数（変換済みは run でなくなるので数に入らない）
  for (;;) {
    const runs = childrenW(p, "r");
    const pieces = [];
    let pos = 0;
    for (const r of runs) {
      const t = runText(r);
      pieces.push({ start: pos, end: pos + t.length, run: r });
      pos += t.length;
    }
    const full = runs.map(runText).join("");
    let m = null, i = 0;
    for (const cand of full.matchAll(CITE_RE)) {
      if (i++ < skip) continue;
      const cEnd = cand.index + cand[0].length;
      const covered = pieces.filter((x) => x.start < cEnd && x.end > cand.index);
      const bad = parseNumbers(cand[1]).filter((n) => !(n >= 1 && n <= items.length));
      if (bad.length) problems.push(`リストに無い番号 [${bad.join(", ")}]: ${cand[0]}`);
      else if (!covered.every((x) => plainRun(x.run))) problems.push(`書式の都合で変換できない引用: ${cand[0]}`);
      else { m = cand; break; }
      skip++;
    }
    if (!m) return;

    const text = m[0], mStart = m.index, mEnd = m.index + text.length;
    const numbers = parseNumbers(m[1]);
    const covered = pieces.filter((x) => x.start < mEnd && x.end > mStart);
    const first = covered[0], last = covered[covered.length - 1];
    // 引用の書式は "[" を含む run（周りの本文と同じ書式）に合わせる
    const rPr = childrenW(first.run, "rPr")[0] || null;
    const before = runText(first.run).slice(0, mStart - first.start);
    const after = runText(last.run).slice(mEnd - last.start);

    if (after) {
      const tail = last.run.cloneNode(true);
      setRunText(tail, after);
      p.insertBefore(tail, last.run.nextSibling);
    }
    // 引用部分の run と、その間にある要素（校正記号など）を取り除く。ブックマークは残す
    const kids = [...p.children];
    const anchorIndex = kids.indexOf(first.run);
    const between = kids.slice(anchorIndex, kids.indexOf(last.run) + 1);
    let head = null;
    if (before) {
      head = first.run.cloneNode(true);
      setRunText(head, before);
    }
    for (const el of between) if (!isW(el, "bookmarkStart") && !isW(el, "bookmarkEnd")) p.removeChild(el);
    const ref = p.children[anchorIndex] || null; // 元の first.run があった位置（この前に入れる）

    const { cit, tag } = makeCitation(numbers, items, text);
    const sdt = doc.createElementNS(W, "w:sdt");
    const sdtPr = sdt.appendChild(doc.createElementNS(W, "w:sdtPr"));
    if (rPr) sdtPr.appendChild(rPr.cloneNode(true));
    sdtPr.appendChild(doc.createElementNS(W, "w:tag")).setAttributeNS(W, "w:val", tag);
    sdtPr.appendChild(doc.createElementNS(W, "w:id")).setAttributeNS(W, "w:val", String(Math.floor(Math.random() * 2 ** 32) - 2 ** 31));
    const content = sdt.appendChild(doc.createElementNS(W, "w:sdtContent"));
    const r = content.appendChild(doc.createElementNS(W, "w:r"));
    if (rPr) r.appendChild(rPr.cloneNode(true));
    r.appendChild(doc.createElementNS(W, "w:t")).textContent = text;

    if (head) p.insertBefore(head, ref);
    p.insertBefore(sdt, ref);

    citations.push({ ...cit, citationTag: tag });
  }
}

function serialize(xmlDoc, original) {
  const out = new XMLSerializer().serializeToString(xmlDoc);
  if (out.startsWith("<?xml")) return out;
  const decl = original.match(/^<\?xml[^>]*\?>\s*/);
  return (decl ? decl[0] : '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n') + out;
}

const normTitle = (t) => plain(t).toLowerCase().replace(/[^a-z0-9]/g, "");

async function readParts(file) {
  if (!window.JSZip) throw new Error("ZIP ライブラリを読み込めていません。通信を確認して再読み込みしてください");
  const zip = await window.JSZip.loadAsync(file);
  const docXml = await zip.file("word/document.xml").async("string");
  let weName = null, weXml = null;
  for (const name of Object.keys(zip.files)) {
    if (!/^word\/webextensions\/webextension\d*\.xml$/.test(name)) continue;
    const x = await zip.file(name).async("string");
    if (x.includes("MENDELEY")) { weName = name; weXml = x; break; }
  }
  const parser = new DOMParser();
  return {
    zip, docXml, weName, weXml,
    doc: parser.parseFromString(docXml, "application/xml"),
    we: weXml ? parser.parseFromString(weXml, "application/xml") : null,
  };
}

async function writeParts(parts) {
  parts.zip.file("word/document.xml", serialize(parts.doc, parts.docXml), { createFolders: false });
  parts.zip.file(parts.weName, serialize(parts.we, parts.weXml), { createFolders: false });
  return parts.zip.generateAsync({
    type: "blob",
    compression: "DEFLATE",
    mimeType: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  });
}

// 本文の Mendeley Cite の引用: [{ tag: w:tag 要素, cit: 引用 JSON }]
function citationTags(doc) {
  const out = [];
  for (const tag of [...doc.getElementsByTagNameNS(W, "tag")]) {
    const val = tag.getAttributeNS(W, "val") || "";
    if (val.startsWith(TAG_PREFIX)) out.push({ tag, cit: JSON.parse(fromBase64Utf8(val.slice(TAG_PREFIX.length))) });
  }
  return out;
}

function prop(we, name) {
  const props = we.getElementsByTagNameNS(WE, "properties")[0];
  let p = [...props.getElementsByTagNameNS(WE, "property")].find((x) => x.getAttribute("name") === name);
  if (!p) {
    p = props.appendChild(we.createElementNS(WE, "we:property"));
    p.setAttribute("name", name);
  }
  return p;
}

// 引用スタイルの登録名が http:// だと Mendeley Cite が Sync error になる（実際の原稿で確認）。https:// に直したら true
function fixStyleId(we) {
  const p = [...we.getElementsByTagNameNS(WE, "property")].find((x) => x.getAttribute("name") === "MENDELEY_CITATIONS_STYLE");
  if (!p) return false;
  let style;
  try { style = JSON.parse(p.getAttribute("value") || ""); } catch { return false; }
  const sid = style && typeof style === "object" ? style.id || "" : "";
  if (!sid.startsWith("http://")) return false;
  style.id = "https://" + sid.slice("http://".length);
  p.setAttribute("value", JSON.stringify(style));
  return true;
}

// Mendeley Cite で文献を挿入した docx（ライブラリ用ファイル）から読んだ、ライブラリの文献。DOI（無ければタイトル）で引く
async function loadLibrary(file) {
  const { doc } = await readParts(file);
  const items = new Map();
  for (const { cit } of citationTags(doc)) for (const it of cit.citationItems || []) items.set(it.id, it);
  if (!items.size) throw new Error("ライブラリ用のファイルに Mendeley Cite の引用がありません。Mendeley Cite で文献を挿入して保存したファイルを選んでください。");
  const byDoi = new Map(), byTitle = new Map();
  for (const it of items.values()) {
    if (it.itemData.DOI) byDoi.set(it.itemData.DOI.toLowerCase(), it);
    byTitle.set(normTitle(it.itemData.title), it);
  }
  return {
    items,
    find(doi, title) {
      const it = byDoi.get((doi || "").toLowerCase()) || byTitle.get(normTitle(title));
      return it ? structuredClone(it) : null;
    },
  };
}

// file: 原稿, entries: Ref_app の文献, libraryFile: ライブラリ用ファイル（任意）
// 戻り値 { blob, result: { count, linked, unlinked, styleFixed, problems } }
export async function convertForMendeley(file, entries, libraryFile = null, stopHeading = "References") {
  const parts = await readParts(file);
  if (!parts.weName) {
    throw new Error("この Word ファイルでは Mendeley Cite がまだ使われていません。Word で Mendeley Cite を開き、引用スタイルを選んで保存してから変換してください。");
  }
  const library = libraryFile ? await loadLibrary(libraryFile) : null;
  const items = [], unlinked = [];
  for (const [i, entry] of entries.entries()) {
    const item = library ? library.find(entry.doi, entry.title) : null;
    if (library && !item) unlinked.push(i + 1);
    items.push(item || (await entryToItem(entry)));
  }

  const body = parts.doc.getElementsByTagNameNS(W, "body")[0];
  const citations = [], problems = [];
  for (const p of [...body.getElementsByTagNameNS(W, "p")]) {
    const text = [...p.getElementsByTagNameNS(W, "t")].map((t) => t.textContent).join("").trim();
    if (text === stopHeading || text.startsWith(stopHeading + " ")) break;
    if (p.parentNode && isW(p.parentNode, "sdtContent")) continue; // 既に Mendeley Cite の引用の中
    await convertParagraph(parts.doc, p, items, citations, problems);
  }

  prop(parts.we, "MENDELEY_CITATIONS").setAttribute("value", JSON.stringify(citations)); // 古い引用データは捨てる
  const styleFixed = fixStyleId(parts.we);
  return {
    blob: await writeParts(parts),
    result: { count: citations.length, linked: library ? entries.length - unlinked.length : 0, unlinked, styleFixed, problems },
  };
}

// Mendeley Cite を使っている原稿を直す（スタイルの登録名の http:// → https://、ライブラリ用ファイルがあれば文献をつなぎ直す）
// 戻り値 { blob, result: { linked, styleFixed, problems } }
export async function repairMendeley(file, libraryFile = null) {
  const parts = await readParts(file);
  if (!parts.weName) throw new Error("この Word ファイルでは Mendeley Cite が使われていません。");
  let linked = 0;
  const problems = new Set();
  if (libraryFile) {
    const library = await loadLibrary(libraryFile);
    const newById = new Map();
    for (const { tag, cit } of citationTags(parts.doc)) {
      cit.citationItems = (cit.citationItems || []).map((item) => {
        if (library.items.has(item.id)) return item;
        const data = item.itemData || {};
        const match = library.find(data.DOI, data.title);
        if (match) { linked++; return match; }
        problems.add(`ライブラリに見つからない文献: ${plain(data.title).slice(0, 80)}`);
        return item;
      });
      const newTag = TAG_PREFIX + toBase64Utf8(JSON.stringify(cit));
      tag.setAttributeNS(W, "w:val", newTag);
      newById.set(cit.citationID, { ...cit, citationTag: newTag });
    }
    const p = prop(parts.we, "MENDELEY_CITATIONS");
    let stored = JSON.parse(p.getAttribute("value") || "[]").map((c) => newById.get(c.citationID) || c);
    const known = new Set(stored.map((c) => c.citationID));
    stored = stored.concat([...newById.values()].filter((c) => !known.has(c.citationID)));
    p.setAttribute("value", JSON.stringify(stored));
  }
  const styleFixed = fixStyleId(parts.we);
  return { blob: await writeParts(parts), result: { linked, styleFixed, problems: [...problems].sort() } };
}

// 結果を利用者向けの文にする（Python 版 describe と同じ文）
export function describe(r) {
  const lines = [];
  if ("count" in r) lines.push(`本文の ${r.count} か所の引用を、Mendeley Cite の引用に変換しました。`);
  if (r.linked) lines.push(`${r.linked} 件の文献を、Mendeley のライブラリの文献とつなぎました。`);
  if (r.unlinked && r.unlinked.length) lines.push(`ライブラリ用ファイルに無かった文献（リストの番号）: ${r.unlinked.join(", ")}。これらはライブラリとつながっていません。`);
  if (r.styleFixed) lines.push("引用スタイルの登録名を http:// から https:// に直しました（Sync error の原因になるため）。");
  if (r.problems && r.problems.length) lines.push("注意:\n" + r.problems.slice(0, 20).join("\n"));
  if (!lines.length) lines.push("直すところはありませんでした。");
  return lines.join("\n");
}
