// 差分エディタ / マージエディタの差分の計算 (MergeView の diffConfig.override に渡す)。
//
// CodeMirror の既定 (scanLimit: 500) は、全文を文字単位で比べ、探索が深さ 250 を超えると「粗い差分」に切り替わる。
// 粗い差分は、長い共通部分が見つからないと、最初の変更から最後の変更までを丸ごと 1 つの変更にする。
// そのため、あちこちに少しずつ変更があって、合計で数百文字を超えるだけで、「最初の変更の行のあとが全部差分」になっていた。
//
// ここでは、次の 2 段で求める。
//   1. 行を 1 文字のトークンに置き換えて、CodeMirror の diff (Myers の O(ND)) で、行単位の差分を求める。探索の深さは、変更した文字数ではなく
//      変更した行数なので、深さの上限に当たりにくく、速い。大きく書き換えたときだけ、時間の上限で、粗い差分に切り替わる。
//   2. 変更のあった行の塊だけを、文字単位で比べ直す (行の中の、変わった所を強調するため)。
// 戻り値は、CodeMirror の Change の配列 (全文の中の位置。順番どおりで、重ならない)。
import {Change, diff} from "@codemirror/merge";

const LINE_BUDGET = 1200;       // 行単位の差分に使ってよい時間 (ms)。超えたら、その先は粗い差分
const HUNK_BUDGET = 300;        // 変更の塊 1 つを、文字単位で比べ直すのに使ってよい時間 (ms)
const TOTAL_BUDGET = 3000;      // 比べ直し全体に使ってよい時間 (ms)。超えたら、残りの塊は、行単位のまま
const REFINE_MAX = 200000;      // 変更の塊が、これより大きいときは、比べ直さない (文字数)
const FIRST_TOKEN = 0x100;
const MAX_TOKENS = (0xD800 - FIRST_TOKEN) + (0xFFFE - 0xE000);  // サロゲートの範囲を除いた、1 文字で表せる行の種類の数

function tokenChar(n) {
  const c = FIRST_TOKEN + n;
  return String.fromCharCode(c < 0xD800 ? c : c + (0xE000 - 0xD800));
}

// 行 (改行も含める) に分けて、各行の先頭の位置 (と、最後に全体の長さ) を返す
function splitLines(text) {
  const lines = [], starts = [0];
  let pos = 0;
  while (pos < text.length) {
    const nl = text.indexOf("\n", pos);
    const end = nl < 0 ? text.length : nl + 1;
    lines.push(text.slice(pos, end));
    starts.push(end);
    pos = end;
  }
  return {lines, starts};
}

export function preciseDiff(a, b) {
  if (a === b) return [];
  const la = splitLines(a), lb = splitLines(b);
  const ids = new Map();
  const tokens = lines => {
    let s = "";
    for (const line of lines) {
      let c = ids.get(line);
      if (c === undefined) {
        if (ids.size >= MAX_TOKENS) return null;
        c = tokenChar(ids.size);
        ids.set(line, c);
      }
      s += c;
    }
    return s;
  };
  const ta = tokens(la.lines), tb = ta === null ? null : tokens(lb.lines);
  if (ta === null || tb === null) return diff(a, b, {scanLimit: 1e9, timeout: LINE_BUDGET});  // 行の種類が多すぎる: 文字単位のまま (時間の上限つき)
  const deadline = Date.now() + TOTAL_BUDGET;
  const out = [];
  for (const ch of diff(ta, tb, {scanLimit: 1e9, timeout: LINE_BUDGET})) {
    const fromA = la.starts[ch.fromA], toA = la.starts[ch.toA], fromB = lb.starts[ch.fromB], toB = lb.starts[ch.toB];
    if (fromA === toA || fromB === toB || toA - fromA > REFINE_MAX || toB - fromB > REFINE_MAX || Date.now() > deadline) {
      out.push(new Change(fromA, toA, fromB, toB));  // 行を足しただけ・消しただけ / 大きすぎる / 時間切れ: 行単位のまま
      continue;
    }
    for (const c of diff(a.slice(fromA, toA), b.slice(fromB, toB), {scanLimit: 1e9, timeout: HUNK_BUDGET}))
      out.push(new Change(fromA + c.fromA, fromA + c.toA, fromB + c.fromB, fromB + c.toB));
  }
  return out;
}

// MergeView の diffConfig (すべての MergeView に、これを渡す)
export const PRECISE_DIFF = {override: preciseDiff};
