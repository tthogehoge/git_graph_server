// 差分の計算 (src/precise_diff.js): CodeMirror の既定 (scanLimit: 500) では、あちこちに少しずつ変更があると、
// 最初の変更から最後の変更までが、丸ごと 1 つの変更になっていた。行単位 + 変更の塊だけ文字単位の計算が、正確で速いことを確かめる。
import test from "node:test";
import assert from "node:assert/strict";
import {presentableDiff} from "@codemirror/merge";
import {preciseDiff, PRECISE_DIFF} from "../src/precise_diff.js";

// 変更の列が、a を b にする正しい差分か: 順番どおり・重ならず、変更の外は同じ
function check(a, b, changes) {
  let pa = 0, pb = 0;
  for (const c of changes) {
    assert.ok(c.fromA >= pa && c.fromB >= pb && c.toA >= c.fromA && c.toB >= c.fromB, "順番どおりで、重ならない");
    assert.equal(a.slice(pa, c.fromA), b.slice(pb, c.fromB), "変更の外は、同じ");
    pa = c.toA; pb = c.toB;
  }
  assert.equal(a.slice(pa), b.slice(pb), "最後の変更のあとも、同じ");
}
const lcsLines = (A, B) => {  // 行の最長共通部分列の長さ (総当たり)
  const d = Array.from({length: A.length + 1}, () => new Array(B.length + 1).fill(0));
  for (let i = A.length - 1; i >= 0; i--) for (let j = B.length - 1; j >= 0; j--) d[i][j] = A[i] === B[j] ? d[i + 1][j + 1] + 1 : Math.max(d[i + 1][j], d[i][j + 1]);
  return d[0][0];
};
const keptLines = (a, changes) => {  // 変更の外に、まるごと残った a の行の数
  let pos = 0, kept = 0;
  for (const line of a.split(/(?<=\n)/).filter(l => l !== "")) {  // (空の本文は、行が 0 本)
    const s = pos, e = pos + line.length;
    pos = e;
    if (!changes.some(c => (c.fromA < e && c.toA > s) || (c.fromA === c.toA && c.fromA > s && c.fromA < e))) kept++;
  }
  return kept;
};
const makeFile = n => Array.from({length: n}, (_, i) => `function handler_${i}(request, response) { const value = compute(${i}, request.params.id); return response.json({id: ${i}, value}); }`);

test("あちこちに少しずつ変更があっても、変更は、変えた所だけ (既定では、最初から最後までが 1 つの変更になっていた)", () => {
  const a = makeFile(2000);
  const b = a.slice();
  b[10] = b[10].replace("compute", "compute2");
  for (let k = 0; k < 40; k++) b[100 + k * 40] = b[100 + k * 40].replace("response.json", "response.status(200).json");
  b[1500] = "// 新しいコメント\n" + b[1500];
  const A = a.join("\n"), B = b.join("\n");

  const before = presentableDiff(A, B, {scanLimit: 500});  // これまで (MergeView の既定)
  assert.equal(before.length, 1, "これまでは、全体が 1 つの変更になる");
  assert.ok(before[0].toA - before[0].fromA > 100000, "これまでは、最初から最後までが変更");

  const changes = presentableDiff(A, B, PRECISE_DIFF);  // いま (MergeView が使う設定そのまま)
  check(A, B, changes);
  assert.equal(changes.length, 42);  // 10 行目の 1 か所 + 40 か所 + 追加した行
  assert.ok(changes.every(c => c.toA - c.fromA < 30 && c.toB - c.fromB < 60), "変更は、どれも小さい");
});

test("ランダムな変更で、正しい差分で、行単位の最小より悪くない (総当たりの最長共通部分列以上の行が、変更の外に残る)", () => {
  let seed = 4242;
  const rnd = n => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed % n; };
  const words = ["alpha", "beta", "gamma", "x", "", "  ", "return", "if (a) {", "}"];
  const make = n => Array.from({length: n}, () => words[rnd(words.length)] + (rnd(4) === 0 ? " " + rnd(3) : "") + "\n");
  for (let t = 0; t < 600; t++) {
    const A = make(rnd(25));
    const B = A.slice();
    for (let k = rnd(6); k > 0; k--) {
      const op = rnd(3), i = rnd(B.length + 1);
      if (op === 0) B.splice(i, 0, ...make(1 + rnd(3)));
      else if (op === 1) B.splice(i, 1 + rnd(3));
      else if (B[i] !== undefined) B[i] = B[i].replace(/a/, "A") + (rnd(2) ? "z" : "");
    }
    const a = A.join(""), b = B.join(""), changes = preciseDiff(a, b);
    check(a, b, changes);
    // 変更の塊を文字単位で見直すと、行単位の最小より、変更の外に残る行が増えることはあっても、減ることはない
    assert.ok(keptLines(a, changes) >= lcsLines(A, B), `行単位の最小より悪くない: ${JSON.stringify(a)} → ${JSON.stringify(b)}`);
  }
});

test("端の例: 空・最後の改行の有無・CRLF・絵文字・同じ本文", () => {
  const cases = [["", ""], ["", "a\nb\n"], ["a\nb\n", ""], ["a\nb\n", "a\nb"], ["a\r\nb\r\n", "a\nb\n"], ["😀 smile\nné\n", "😀 smile!\nne\u0301\n"], ["same\n", "same\n"], ["a", "b"]];
  for (const [a, b] of cases) check(a, b, preciseDiff(a, b));
  assert.deepEqual(preciseDiff("same\n", "same\n"), []);
  assert.equal(preciseDiff("a\nb\nc\n", "a\nB\nc\n").length, 1);
});

test("行の中の変わった所は、文字単位で分かる", () => {
  const changes = preciseDiff("const x = 1;\nconst y = 2;\n", "const x = 1;\nconst y = 3;\n");
  assert.equal(changes.length, 1);
  assert.equal("const x = 1;\nconst y = 2;\n".slice(changes[0].fromA, changes[0].toA), "2");  // 行ごとではなく、変わった 1 文字
});

test("大きなファイル: 2 万行の、2000 か所の変更が速く、行の種類が多すぎても、長い 1 行でも壊れない", () => {
  const big = n => Array.from({length: n}, (_, i) => `line ${i}: ${"abcdefghij".repeat(1 + (i % 5))} value=${i * 7}\n`);
  const lines = big(20000), edited = lines.slice();
  for (let i = 0; i < 20000; i += 10) edited[i] = edited[i].replace("value", "VALUE");
  const a = lines.join(""), b = edited.join("");
  const t0 = Date.now(), changes = preciseDiff(a, b);
  const elapsed = Date.now() - t0;
  check(a, b, changes);
  assert.equal(changes.length, 2000);
  assert.ok(elapsed < 3000, `2 万行の差分が速い (${elapsed} ms)`);

  const many = Array.from({length: 70000}, (_, i) => `unique line number ${i}\n`);  // 行の種類が、1 文字のトークンで表せる数を超える
  const m = many.join(""), m2 = many.map((l, i) => (i === 35000 ? "changed\n" : l)).join("");
  check(m, m2, preciseDiff(m, m2));

  const one = "x".repeat(300000);  // 改行の無い、長い 1 行
  const one2 = one.slice(0, 150000) + "Y" + one.slice(150001);
  check(one, one2, preciseDiff(one, one2));
});

test("全く別の大きなファイルでも、時間の上限で終わり、正しい差分を返す", () => {
  const a = Array.from({length: 20000}, (_, i) => `a ${i}\n`).join(""), b = Array.from({length: 20000}, (_, i) => `b ${i * 3}\n`).join("");
  const t0 = Date.now(), changes = preciseDiff(a, b);
  check(a, b, changes);
  assert.ok(Date.now() - t0 < 6000, "時間の上限で打ち切る");
});
