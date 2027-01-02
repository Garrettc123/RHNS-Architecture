/* Picture search for grid puzzles.
 *
 * 1. Enumerate. Start from every example's input and apply small picture
 *    operations (crop, keep a colour, cut into objects, pick the largest, ...)
 *    to all examples at once, cheapest first. Keep every distinct result.
 * 2. Learn. Every picture of the right size is a feature. Look for the
 *    cheapest small decision rule over those features that reproduces every
 *    training output exactly.
 * 3. Vote. All rules that fit vote on the test output, weighted by simplicity.
 *
 * Every operation is a function of one input grid only, so a rule can be
 * replayed on a single grid without the other examples (see render()).
 * Plain C, no dependencies, no floating point in the search. One call at a time.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>

typedef unsigned char u8;
typedef unsigned long long u64;

#ifndef SCALE
#define SCALE 1 /* limits on pictures, features and tests grow with this */
#endif
enum { MAXS = 30, MAXE = 16, MAXQ = 6, MAXL = 40, MAXST = 400000 * SCALE, HBITS = SCALE > 4 ? 23 : SCALE > 1 ? 22 : 20, MAXCOST = 80 };

typedef struct { short x, y, h, w; u8 *p; } Img; /* x, y: row and column in the original input */
typedef struct { Img *im[MAXE]; u8 n[MAXE]; u8 list, term; short cost, op, mask; int par; } State; /* mask: colours in it */

static u8 *ar;
static size_t acap, apos;
static int oom; /* set by a request that did not fit; every later one fails too until it is cleared, so checking the last is enough */
static long work;

#ifdef __SANITIZE_ADDRESS__ /* test build: leave a guarded gap behind every allocation */
#include <sanitizer/asan_interface.h>
enum { GAP = 16 };
#define FENCE(p, n, m) (ASAN_UNPOISON_MEMORY_REGION(p, n), ASAN_POISON_MEMORY_REGION((u8 *)(p) + (n), (m) - (n)))
#else
enum { GAP = 0 };
#define FENCE(p, n, m) ((void)0)
#endif
static void *al(size_t n) {
  size_t m = ((n + 7) & ~(size_t)7) + GAP;
  if (oom || apos + m > acap) { oom = 1; return 0; }
  void *r = ar + apos;
  apos += m;
  FENCE(r, n, m);
  return r;
}

static Img CAN[MAXE]; /* the original inputs: canvases for embedding */

#define AT(a, i, j) ((a)->p[(i) * (a)->w + (j)])
#define INB(a, i, j) ((i) >= 0 && (j) >= 0 && (i) < (a)->h && (j) < (a)->w)
static const int DI[8] = {-1, 1, 0, 0, -1, -1, 1, 1}, DJ[8] = {0, 0, -1, 1, -1, 1, -1, 1};

static int mk(Img *o, int h, int w, int x, int y) {
  if (h < 1 || w < 1 || h > MAXS || w > MAXS) return 0;
  o->p = al((size_t)h * w);
  if (!o->p) return 0;
  o->h = h; o->w = w; o->x = x; o->y = y;
  memset(o->p, 0, (size_t)h * w);
  work += h * w + 20;
  return 1;
}
static int same(const Img *a, Img *o) { return mk(o, a->h, a->w, a->x, a->y); }
static int copy(const Img *a, Img *o) {
  if (!same(a, o)) return 0;
  memcpy(o->p, a->p, (size_t)a->h * a->w);
  return 1;
}
static int sub(const Img *a, Img *o, int r, int c, int h, int w) {
  if (!mk(o, h, w, a->x + r, a->y + c)) return 0;
  for (int i = 0; i < h; i++) memcpy(o->p + i * w, a->p + (r + i) * a->w + c, w);
  return 1;
}

static void hist(const Img *a, int *c) {
  memset(c, 0, 10 * sizeof(int));
  for (int k = 0; k < a->h * a->w; k++) c[a->p[k]]++;
}
static int major(const Img *a) {
  int c[10], b = 0;
  hist(a, c);
  for (int k = 1; k < 10; k++) if (c[k] && (!b || c[k] > c[b])) b = k;
  return b;
}
static int minorc(const Img *a) {
  int c[10], b = 0;
  hist(a, c);
  for (int k = 1; k < 10; k++) if (c[k] && (!b || c[k] < c[b])) b = k;
  return b;
}

/* ---- one picture in, one picture out ------------------------------------ */

static int o_crop(const Img *a, Img *o, int k, int e) {
  int r0 = 99, r1 = -1, c0 = 99, c1 = -1;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (AT(a, i, j)) {
    if (i < r0) r0 = i;
    if (i > r1) r1 = i;
    if (j < c0) c0 = j;
    if (j > c1) c1 = j;
  }
  return r1 >= 0 && sub(a, o, r0, c0, r1 - r0 + 1, c1 - c0 + 1);
}
static int o_keep(const Img *a, Img *o, int k, int e) {
  if (!same(a, o)) return 0;
  for (int q = 0; q < a->h * a->w; q++) o->p[q] = a->p[q] == k ? k : 0;
  return 1;
}
static int o_drop(const Img *a, Img *o, int k, int e) {
  if (!same(a, o)) return 0;
  for (int q = 0; q < a->h * a->w; q++) o->p[q] = a->p[q] == k ? 0 : a->p[q];
  return 1;
}
static int o_rel(const Img *a, Img *o, int k, int e) {
  int c[10], n = a->h * a->w, m = major(a), l = minorc(a);
  if (!m) return 0;
  if (k == 0) return o_keep(a, o, m, e);
  if (k == 1) return o_drop(a, o, m, e);
  if (k == 2) return o_keep(a, o, l, e);
  if (k == 3) return o_drop(a, o, l, e);
  if (!same(a, o)) return 0;
  hist(a, c);
  if (k == 4) { /* make the most common colour the background */
    if (c[m] <= c[0]) return 0;
    for (int q = 0; q < n; q++) o->p[q] = a->p[q] == m ? 0 : a->p[q] ? a->p[q] : m;
  } else if (k == 5) { /* negative */
    for (int q = 0; q < n; q++) o->p[q] = a->p[q] ? 0 : m;
  } else if (k == 6) { /* colours by frequency rank */
    u8 r[10] = {0};
    for (int x = 1; x < 10; x++) if (c[x]) {
      r[x] = 1;
      for (int y = 1; y < 10; y++) if (c[y] > c[x] || (c[y] == c[x] && y < x)) r[x]++;
    }
    for (int q = 0; q < n; q++) o->p[q] = r[a->p[q]];
  } else if (k == 7) { /* swap the two colours */
    int x = 0, y = 0;
    for (int z = 1; z < 10; z++) if (c[z]) { if (!x) x = z; else if (!y) y = z; else return 0; }
    if (!y) return 0;
    for (int q = 0; q < n; q++) o->p[q] = a->p[q] == x ? y : a->p[q] == y ? x : 0;
  } else { /* one colour: the main one, or the rarest */
    if (k == 9) m = l;
    for (int q = 0; q < n; q++) o->p[q] = a->p[q] ? m : 0;
  }
  return 1;
}
static int o_rigid(const Img *a, Img *o, int k, int e) {
  int h = a->h, w = a->w, t = k >= 4;
  if (!mk(o, t ? w : h, t ? h : w, a->x, a->y)) return 0;
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) {
    int r = i, c = j;
    if (k == 1) c = w - 1 - j;
    if (k == 2) r = h - 1 - i;
    if (k == 3) { r = h - 1 - i; c = w - 1 - j; }
    if (k == 4) { r = j; c = i; }
    if (k == 5) { r = w - 1 - j; c = h - 1 - i; }
    if (k == 6) { r = j; c = h - 1 - i; }
    if (k == 7) { r = w - 1 - j; c = i; }
    AT(o, r, c) = AT(a, i, j);
  }
  return 1;
}
static int o_half(const Img *a, Img *o, int k, int e) {
  int h = a->h, w = a->w;
  if (k < 2 ? w < 2 : h < 2) return 0;
  if (k == 0) return sub(a, o, 0, 0, h, w / 2);
  if (k == 1) return sub(a, o, 0, w - w / 2, h, w / 2);
  if (k == 2) return sub(a, o, 0, 0, h / 2, w);
  return sub(a, o, h - h / 2, 0, h / 2, w);
}

static u8 mark[MAXS * MAXS];
static short stk[MAXS * MAXS * 9];

static void outside(const Img *a, int dirs) { /* background reachable from the edge */
  int h = a->h, w = a->w, sp = 0;
  memset(mark, 0, (size_t)h * w);
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++)
    if ((i == 0 || j == 0 || i == h - 1 || j == w - 1) && !AT(a, i, j)) { mark[i * w + j] = 1; stk[sp++] = i * w + j; }
  while (sp) {
    int q = stk[--sp], i = q / w, j = q % w;
    for (int d = 0; d < dirs; d++) {
      int r = i + DI[d], c = j + DJ[d];
      if (INB(a, r, c) && !AT(a, r, c) && !mark[r * w + c]) { mark[r * w + c] = 1; stk[sp++] = r * w + c; }
    }
  }
}
static int o_fill(const Img *a, Img *o, int k, int e) { /* bit 0: leaks at corners; bit 1: only the holes */
  int h = a->h, w = a->w, any = 0;
  if (h < 3 || w < 3 || !same(a, o)) return 0;
  outside(a, k & 1 ? 8 : 4);
  if (!(k & 2)) memcpy(o->p, a->p, (size_t)h * w);
  for (int s = 0; s < h * w; s++) if (!a->p[s] && !mark[s]) {
    int adj[10] = {0}, sp = 0, n = 0;
    static short cells[MAXS * MAXS];
    mark[s] = 2; stk[sp++] = s; any = 1;
    while (sp) {
      int q = stk[--sp], i = q / w, j = q % w;
      cells[n++] = q;
      for (int d = 0; d < 4; d++) {
        int r = i + DI[d], c = j + DJ[d];
        if (!INB(a, r, c)) continue;
        if (AT(a, r, c)) adj[AT(a, r, c)]++;
        else if (!mark[r * w + c]) { mark[r * w + c] = 2; stk[sp++] = r * w + c; }
      }
    }
    int b = 1;
    for (int c = 2; c < 10; c++) if (adj[c] > adj[b]) b = c;
    for (int q = 0; q < n; q++) o->p[cells[q]] = b;
  }
  return any || !(k & 2) || 1;
}
static int o_hollow(const Img *a, Img *o, int k, int e) { /* 0,1: outline only; 2,3: inside only (4 or 8 neighbours) */
  if (!same(a, o)) return 0;
  int dirs = k & 1 ? 8 : 4;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (AT(a, i, j)) {
    int full = 1;
    for (int d = 0; d < dirs && full; d++) { int r = i + DI[d], c = j + DJ[d]; if (!INB(a, r, c) || !AT(a, r, c)) full = 0; }
    if (full == (k >> 1)) AT(o, i, j) = AT(a, i, j);
  }
  return 1;
}
static int o_ring(const Img *a, Img *o, int k, int e) { /* background cells touching something */
  if (!same(a, o)) return 0;
  int lo = k == 2 ? 4 : 0, hi = k ? 8 : 4;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (!AT(a, i, j))
    for (int d = lo; d < hi; d++) { int r = i + DI[d], c = j + DJ[d]; if (INB(a, r, c) && AT(a, r, c)) { AT(o, i, j) = AT(a, r, c); break; } }
  return 1;
}
static const int RAYS[14] = {1, 2, 4, 8, 12, 3, 15, 16, 32, 64, 128, 16 | 128, 32 | 64, 240};
static int o_ray(const Img *a, Img *o, int k, int e) { /* extend every cell; k >= 14 passes through cells in the way (the farthest source wins) */
  if (!copy(a, o)) return 0;
  int set = RAYS[k % 14], thru = k >= 14, n = a->h * a->w;
  for (int d = 0; d < 8; d++) if (set >> d & 1) {
    int back = DI[d] < 0 || (!DI[d] && DJ[d] < 0);
    for (int t = 0; t < n; t++) {
      int s = back ? n - 1 - t : t, i = s / a->w, j = s % a->w, x = a->p[s];
      if (!x) continue;
      int r = i + DI[d], c = j + DJ[d];
      if (thru && INB(a, i - DI[d], j - DJ[d]) && AT(o, i - DI[d], j - DJ[d])) continue; /* already inside another ray */
      while (INB(a, r, c)) {
        if (AT(a, r, c)) { if (!thru) break; }
        else if (!AT(o, r, c)) AT(o, r, c) = x;
        r += DI[d]; c += DJ[d];
      }
    }
  }
  work += n * 4;
  return 1;
}
static int o_link(const Img *a, Img *o, int k, int e) { /* join equal colours that see each other */
  if (!copy(a, o)) return 0;
  int set = k == 0 ? 8 : k == 1 ? 2 : k == 2 ? 10 : k == 3 ? (64 | 128) : 0;
  for (int d = 0; d < 8; d++) if (set >> d & 1)
    for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (AT(a, i, j)) {
      int r = i + DI[d], c = j + DJ[d], n = 0;
      while (INB(a, r, c) && !AT(a, r, c)) { r += DI[d]; c += DJ[d]; n++; }
      if (n && INB(a, r, c) && AT(a, r, c) == AT(a, i, j))
        for (r -= DI[d], c -= DJ[d]; n--; r -= DI[d], c -= DJ[d]) AT(o, r, c) = AT(a, i, j);
    }
  return 1;
}
static int o_fall(const Img *a, Img *o, int k, int e) { /* cells fall up, down, left or right */
  if (!same(a, o)) return 0;
  int h = a->h, w = a->w;
  if (k < 2) for (int j = 0; j < w; j++) {
    int t = k ? h - 1 : 0;
    for (int s = 0; s < h; s++) { int i = k ? h - 1 - s : s; if (AT(a, i, j)) { AT(o, t, j) = AT(a, i, j); t += k ? -1 : 1; } }
  } else for (int i = 0; i < h; i++) {
    int t = k == 3 ? w - 1 : 0;
    for (int s = 0; s < w; s++) { int j = k == 3 ? w - 1 - s : s; if (AT(a, i, j)) { AT(o, i, t) = AT(a, i, j); t += k == 3 ? -1 : 1; } }
  }
  return 1;
}
static int o_squeeze(const Img *a, Img *o, int k, int e) { /* drop empty, repeated or solid lines */
  int h = a->h, w = a->w, nr = 0, nc = 0;
  u8 R[MAXS], C[MAXS];
  for (int i = 0; i < h; i++) {
    int drop;
    if (k == 0) { drop = 1; for (int j = 0; j < w; j++) if (AT(a, i, j)) drop = 0; }
    else if (k == 1) { drop = i > 0; for (int j = 0; j < w && drop; j++) if (AT(a, i, j) != AT(a, i - 1, j)) drop = 0; }
    else { drop = AT(a, i, 0) != 0; for (int j = 1; j < w && drop; j++) if (AT(a, i, j) != AT(a, i, 0)) drop = 0; }
    if (!drop) R[nr++] = i;
  }
  for (int j = 0; j < w; j++) {
    int drop;
    if (k == 0) { drop = 1; for (int i = 0; i < h; i++) if (AT(a, i, j)) drop = 0; }
    else if (k == 1) { drop = j > 0; for (int i = 0; i < h && drop; i++) if (AT(a, i, j) != AT(a, i, j - 1)) drop = 0; }
    else { drop = AT(a, 0, j) != 0; for (int i = 1; i < h && drop; i++) if (AT(a, i, j) != AT(a, 0, j)) drop = 0; }
    if (!drop) C[nc++] = j;
  }
  if (!nr || !nc || (nr == h && nc == w)) return 0;
  if (!mk(o, nr, nc, a->x, a->y)) return 0;
  for (int i = 0; i < nr; i++) for (int j = 0; j < nc; j++) AT(o, i, j) = AT(a, R[i], C[j]);
  return 1;
}
static int o_scale(const Img *a, Img *o, int k, int e) { /* 0: undo a uniform enlargement; k: enlarge k times */
  int h = a->h, w = a->w;
  if (k) {
    if (!mk(o, h * k, w * k, a->x, a->y)) return 0;
    for (int i = 0; i < h * k; i++) for (int j = 0; j < w * k; j++) AT(o, i, j) = AT(a, i / k, j / k);
    return 1;
  }
  for (int f = h > w ? h : w; f > 1; f--) if (h % f == 0 && w % f == 0) {
    int ok = 1;
    for (int i = 0; i < h && ok; i++) for (int j = 0; j < w; j++) if (AT(a, i, j) != AT(a, i / f * f, j / f * f)) { ok = 0; break; }
    if (!ok) continue;
    if (!mk(o, h / f, w / f, a->x, a->y)) return 0;
    for (int i = 0; i < h / f; i++) for (int j = 0; j < w / f; j++) AT(o, i, j) = AT(a, i * f, j * f);
    return 1;
  }
  return 0;
}
static int o_tile(const Img *a, Img *o, int k, int e) {
  static const int TH[6] = {1, 2, 2, 1, 3, 3}, TW[6] = {2, 1, 2, 3, 1, 3};
  if (!mk(o, a->h * TH[k], a->w * TW[k], a->x, a->y)) return 0;
  for (int i = 0; i < o->h; i++) for (int j = 0; j < o->w; j++) AT(o, i, j) = AT(a, i % a->h, j % a->w);
  return 1;
}
static int o_mirror(const Img *a, Img *o, int k, int e) {
  int h = a->h, w = a->w, H = k == 0 || k == 3 ? h : 2 * h, W = k == 1 || k == 4 ? w : 2 * w;
  if (!mk(o, H, W, a->x, a->y)) return 0;
  for (int i = 0; i < H; i++) for (int j = 0; j < W; j++) {
    int r = i, c = j;
    if (k == 3) c = j < w ? w - 1 - j : j - w;
    else if (c >= w) c = 2 * w - 1 - c;
    if (k == 4) r = i < h ? h - 1 - i : i - h;
    else if (r >= h) r = 2 * h - 1 - r;
    if (k == 5) { /* four turns of a square */
      if (h != w) return 0;
      int qi = i / h, qj = j / w, a1 = i % h, b1 = j % w;
      if (!qi && !qj) { r = a1; c = b1; }
      if (!qi && qj) { r = h - 1 - b1; c = a1; }
      if (qi && qj) { r = h - 1 - a1; c = w - 1 - b1; }
      if (qi && !qj) { r = b1; c = h - 1 - a1; }
    }
    AT(o, i, j) = AT(a, r, c);
  }
  return 1;
}
static int o_solid(const Img *a, Img *o, int k, int e) { /* one colour everywhere, or a single cell of it */
  int c = k & 1 ? minorc(a) : major(a);
  if (!c) return 0;
  if (k >= 4) { /* each row or column in its own main colour */
    if (!same(a, o)) return 0;
    for (int s = 0; s < (k == 4 ? a->h : a->w); s++) {
      int n[10] = {0}, b = 0;
      for (int t = 0; t < (k == 4 ? a->w : a->h); t++) n[k == 4 ? AT(a, s, t) : AT(a, t, s)]++;
      for (int x = 1; x < 10; x++) if (n[x] && (!b || n[x] > n[b])) b = x;
      for (int t = 0; t < (k == 4 ? a->w : a->h); t++) *(k == 4 ? &AT(o, s, t) : &AT(o, t, s)) = b;
    }
    return 1;
  }
  if (k >= 2) { if (!mk(o, 1, 1, a->x, a->y)) return 0; }
  else if (!same(a, o)) return 0;
  memset(o->p, c, (size_t)o->h * o->w);
  return 1;
}
static int o_spread(const Img *a, Img *o, int k, int e) { /* every cell takes its nearest colour */
  if (!major(a) || !copy(a, o)) return 0;
  int h = a->h, w = a->w, head = 0, tail = 0, dirs = k ? 8 : 4;
  static short q[MAXS * MAXS];
  for (int s = 0; s < h * w; s++) if (a->p[s]) q[tail++] = s;
  while (head < tail) {
    int s = q[head++], i = s / w, j = s % w;
    for (int d = 0; d < dirs; d++) { int r = i + DI[d], c = j + DJ[d]; if (INB(a, r, c) && !AT(o, r, c)) { AT(o, r, c) = o->p[s]; q[tail++] = r * w + c; } }
  }
  return 1;
}
static int axis(const Img *a, int col) { /* best mirror axis: reflected index = result - index */
  int L = col ? a->w : a->h, M = col ? a->h : a->w, best = -1, bm = 0;
  for (int s = L / 2; s <= 2 * L - 2 - L / 2; s++) {
    int m = 0, bad = 0;
    for (int u = 0; u < L && !bad; u++) {
      int v = s - u;
      if (v <= u || v >= L) continue;
      for (int t = 0; t < M; t++) {
        u8 x = col ? AT(a, t, u) : AT(a, u, t), y = col ? AT(a, t, v) : AT(a, v, t);
        if (x && y) { if (x == y) m++; else { bad = 1; break; } }
      }
    }
    if (!bad && m > bm) { bm = m; best = s; }
  }
  work += a->h * a->w * 6;
  return bm * 4 >= a->h * a->w ? best : -1;
}
static int o_sym(const Img *a, Img *o, int k, int e) { /* fill blanks from the mirror image */
  int h = a->h, w = a->w;
  if (k == 6) {
    int sc = axis(a, 1), sr = axis(a, 0);
    if ((sc < 0 && sr < 0) || !copy(a, o)) return 0;
    for (int pass = 0; pass < 2; pass++) for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) if (!AT(o, i, j)) {
      int r = sr - i, c = sc - j;
      if (sc >= 0 && c >= 0 && c < w && AT(o, i, c)) AT(o, i, j) = AT(o, i, c);
      else if (sr >= 0 && r >= 0 && r < h && AT(o, r, j)) AT(o, i, j) = AT(o, r, j);
      else if (h == w && AT(o, j, i)) AT(o, i, j) = AT(o, j, i);
    }
    return 1;
  }
  if (k >= 3 && h != w) return 0;
  if (!copy(a, o)) return 0;
  static const int USE[6] = {2, 4, 14, 16, 32, 254};
  for (int m = 1; m < 8; m++) if (USE[k] >> m & 1)
    for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) if (!AT(o, i, j)) {
      int r = i, c = j;
      if (m == 1) c = w - 1 - j;
      if (m == 2) r = h - 1 - i;
      if (m == 3) { r = h - 1 - i; c = w - 1 - j; }
      if (m == 4) { r = j; c = i; }
      if (m == 5) { r = w - 1 - j; c = h - 1 - i; }
      if (m == 6) { r = j; c = h - 1 - i; }
      if (m == 7) { r = w - 1 - j; c = i; }
      AT(o, i, j) = AT(a, r, c);
    }
  return 1;
}
static int o_period(const Img *a, Img *o, int k, int e) { /* complete the smallest repeating pattern */
  int h = a->h, w = a->w, n = h * w, bp = 0, bq = 0, ba = n / 2 + 1;
  static u8 v[MAXS * MAXS];
  for (int p = 1; p <= h; p++) for (int q = 1; q <= w; q++) if (p * q < ba && (k == 0 || (k == 1 ? q == w : p == h))) {
    memset(v, 0, (size_t)p * q);
    int ok = 1;
    for (int s = 0; s < n && ok; s++) if (a->p[s]) {
      u8 *t = &v[s / w % p * q + s % w % q];
      if (!*t) *t = a->p[s]; else if (*t != a->p[s]) ok = 0;
    }
    if (!ok) continue;
    for (int s = 0; s < p * q && ok; s++) if (!v[s]) ok = 0;
    if (ok) { bp = p; bq = q; ba = p * q; }
  }
  work += n * 20;
  if (!bp || !same(a, o)) return 0;
  memset(v, 0, (size_t)bp * bq);
  for (int s = 0; s < n; s++) if (a->p[s]) v[s / w % bp * bq + s % w % bq] = a->p[s];
  for (int s = 0; s < n; s++) o->p[s] = v[s / w % bp * bq + s % w % bq];
  return 1;
}

static short lab[MAXS * MAXS];
static int nlab, lsize[MAXS * MAXS + 1];
static void label(const Img *a, int dirs, int multi) {
  int h = a->h, w = a->w;
  memset(lab, 0, sizeof(short) * h * w);
  nlab = 0;
  for (int s = 0; s < h * w; s++) if (a->p[s] && !lab[s]) {
    int sp = 0, n = 0;
    lab[s] = ++nlab; stk[sp++] = s;
    while (sp) {
      int q = stk[--sp], i = q / w, j = q % w;
      n++;
      for (int d = 0; d < dirs; d++) {
        int r = i + DI[d], c = j + DJ[d];
        if (INB(a, r, c) && !lab[r * w + c] && AT(a, r, c) && (multi || AT(a, r, c) == a->p[q])) { lab[r * w + c] = nlab; stk[sp++] = r * w + c; }
      }
    }
    lsize[nlab] = n;
  }
  work += h * w * 3;
}
static int o_denoise(const Img *a, Img *o, int k, int e) { /* remove specks; k = 3 paints them over instead */
  if (!same(a, o)) return 0;
  label(a, k == 1 ? 4 : 8, 0);
  int lim = k == 2 ? 2 : 1;
  for (int s = 0; s < a->h * a->w; s++) if (a->p[s]) {
    if (lsize[lab[s]] > lim) o->p[s] = a->p[s];
    else if (k == 3) {
      int n[10] = {0}, b = 0, i = s / a->w, j = s % a->w;
      for (int d = 0; d < 8; d++) { int r = i + DI[d], c = j + DJ[d]; if (INB(a, r, c)) n[AT(a, r, c)]++; }
      for (int c = 1; c < 10; c++) if (n[c] > n[b]) b = c;
      o->p[s] = b;
    }
  }
  return 1;
}
static int o_edge(const Img *a, Img *o, int k, int e) { /* 0: trim one cell; 1: add a blank margin; 2: keep only the edge */
  if (k == 0) return a->h > 2 && a->w > 2 && sub(a, o, 1, 1, a->h - 2, a->w - 2);
  if (k == 1) {
    if (!mk(o, a->h + 2, a->w + 2, a->x - 1, a->y - 1)) return 0;
    for (int i = 0; i < a->h; i++) memcpy(&AT(o, i + 1, 1), &AT(a, i, 0), a->w);
    return 1;
  }
  if (!same(a, o)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (!i || !j || i == a->h - 1 || j == a->w - 1) AT(o, i, j) = AT(a, i, j);
  return 1;
}
static int o_self(const Img *a, Img *o, int k, int e) { /* a copy of the picture at each chosen cell */
  int h = a->h, w = a->w, c = k == 3 ? minorc(a) : major(a);
  if (h * w < 2 || !mk(o, h * h, w * w, a->x, a->y)) return 0;
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) {
    int x = AT(a, i, j), on = k == 0 ? x != 0 : k == 1 ? x == 0 : x == c;
    if (on) for (int r = 0; r < h; r++) memcpy(&AT(o, i * h + r, j * w), &AT(a, r, 0), w);
  }
  return 1;
}
static int o_roll(const Img *a, Img *o, int k, int e) {
  if (!same(a, o)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) AT(o, (i + DI[k] + a->h) % a->h, (j + DJ[k] + a->w) % a->w) = AT(a, i, j);
  return 1;
}


static int o_diag(const Img *a, Img *o, int k, int e) { /* complete a pattern of diagonal stripes */
  int h = a->h, w = a->w;
  for (int m = 2; m <= 10 && m < h + w - 1; m++) {
    int v[10] = {0}, ok = 1;
    for (int i = 0; i < h && ok; i++) for (int j = 0; j < w; j++) if (AT(a, i, j)) {
      int c = k ? ((i - j) % m + m) % m : (i + j) % m;
      if (!v[c]) v[c] = AT(a, i, j); else if (v[c] != AT(a, i, j)) { ok = 0; break; }
    }
    for (int c = 0; c < m; c++) if (!v[c]) ok = 0;
    if (!ok) continue;
    if (!same(a, o)) return 0;
    for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) AT(o, i, j) = v[k ? ((i - j) % m + m) % m : (i + j) % m];
    return 1;
  }
  return 0;
}
static int o_reach(const Img *a, Img *o, int k, int e) { /* each cell takes the nearest colour in its row (0) or column (1) */
  if (!same(a, o)) return 0;
  int h = a->h, w = a->w;
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) {
    if (AT(a, i, j)) { AT(o, i, j) = AT(a, i, j); continue; }
    for (int d = 1; d < (k ? h : w); d++) {
      int x = k ? (i >= d ? AT(a, i - d, j) : 0) : (j >= d ? AT(a, i, j - d) : 0), y = k ? (i + d < h ? AT(a, i + d, j) : 0) : (j + d < w ? AT(a, i, j + d) : 0);
      if (x || y) { AT(o, i, j) = x && y && x != y ? 0 : x ? x : y; break; }
    }
  }
  work += h * w * 4;
  return 1;
}
static int o_box(const Img *a, Img *o, int k, int e) { /* fill the box around everything; an empty picture becomes solid */
  int c = major(a);
  if (!c) { if (!same(a, o)) return 0; memset(o->p, 1, (size_t)a->h * a->w); return 1; }
  int r0 = 99, r1 = -1, c0 = 99, c1 = -1;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (AT(a, i, j)) { if (i < r0) r0 = i; if (i > r1) r1 = i; if (j < c0) c0 = j; if (j > c1) c1 = j; }
  if (!same(a, o)) return 0;
  for (int i = r0; i <= r1; i++) for (int j = c0; j <= c1; j++) AT(o, i, j) = c;
  return 1;
}
static int o_spot(const Img *a, Img *o, int k, int e) { /* 0: the centre; 1-4: one corner; 5: all corners */
  if (!same(a, o)) return 0;
  int h = a->h, w = a->w, c = major(a);
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) {
    int t = i == 0, b = i == h - 1, l = j == 0, r = j == w - 1;
    int on = k == 0 ? (i == h / 2 || i == (h - 1) / 2) && (j == w / 2 || j == (w - 1) / 2) : k == 1 ? t && l : k == 2 ? t && r : k == 3 ? b && l : k == 4 ? b && r : (t || b) && (l || r);
    if (on) AT(o, i, j) = AT(a, i, j) ? AT(a, i, j) : k == 0 ? c : 0;
  }
  return 1;
}
static int o_blank(const Img *a, Img *o, int k, int e) { /* 0: the largest blank rectangle; k: every blank k x k square */
  int h = a->h, w = a->w, c = major(a);
  if (!c) c = 1;
  if (!same(a, o)) return 0;
  if (k) {
    for (int i = 0; i + k <= h; i++) for (int j = 0; j + k <= w; j++) {
      int ok = 1;
      for (int r = 0; r < k && ok; r++) for (int q = 0; q < k; q++) if (AT(a, i + r, j + q)) { ok = 0; break; }
      if (ok) for (int r = 0; r < k; r++) for (int q = 0; q < k; q++) AT(o, i + r, j + q) = c;
    }
    work += h * w * k;
    return 1;
  }
  int run[MAXS] = {0}, best = 0, bi = 0, bj = 0, bh = 0, bw = 0;
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) {
    if (j == 0) for (int q = 0; q < w; q++) run[q] = AT(a, i, q) ? 0 : run[q] + 1;
    int m = 99;
    for (int q = j; q < w; q++) { if (run[q] < m) m = run[q]; if (!m) break; if (m * (q - j + 1) > best) { best = m * (q - j + 1); bh = m; bw = q - j + 1; bi = i - m + 1; bj = j; } }
  }
  work += h * w * 8;
  if (best < 2) return 0;
  for (int i = 0; i < bh; i++) for (int j = 0; j < bw; j++) AT(o, bi + i, bj + j) = c;
  return 1;
}
static int o_unfold(const Img *a, Img *o, int k, int e) { /* mirror everything around the middle of one colour */
  int c = k == 0 ? minorc(a) : k == 10 ? major(a) : k, r0 = 99, r1 = -1, c0 = 99, c1 = -1;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (AT(a, i, j) == c && c) { if (i < r0) r0 = i; if (i > r1) r1 = i; if (j < c0) c0 = j; if (j > c1) c1 = j; }
  if (r1 < 0 || !copy(a, o)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (!AT(o, i, j)) {
    int r = r0 + r1 - i, q = c0 + c1 - j, v = 0;
    if (INB(a, i, q)) v = AT(a, i, q);
    if (!v && INB(a, r, j)) v = AT(a, r, j);
    if (!v && INB(a, r, q)) v = AT(a, r, q);
    AT(o, i, j) = v;
  }
  return 1;
}
static int o_pull(const Img *a, Img *o, int k, int e) { /* everything else slides until it touches colour k (0: the main colour) */
  int h = a->h, w = a->w, c = k ? k : major(a), any = 0;
  if (!c || !same(a, o)) return 0;
  Img b = *a;
  static u8 t[MAXS * MAXS];
  for (int s = 0; s < h * w; s++) { t[s] = a->p[s] == c ? 0 : a->p[s]; if (a->p[s] == c) { o->p[s] = c; any = 1; } }
  b.p = t;
  label(&b, 8, 1);
  if (!any || !nlab || nlab > 30) return 0;
  for (int q = 1; q <= nlab; q++) {
    int bd = 99, dd = -1;
    for (int d = 0; d < 4; d++) for (int s = 0; s < h * w; s++) if (lab[s] == q) {
      int r = s / w + DI[d], y = s % w + DJ[d], g = 0;
      while (INB(a, r, y) && AT(a, r, y) != c) { r += DI[d]; y += DJ[d]; g++; }
      if (INB(a, r, y) && g < bd) { bd = g; dd = d; }
    }
    for (int s = 0; s < h * w; s++) if (lab[s] == q) {
      int r = s / w, y = s % w;
      if (dd >= 0) { r += DI[dd] * bd; y += DJ[dd] * bd; }
      if (INB(a, r, y) && AT(o, r, y) != c) AT(o, r, y) = a->p[s];
    }
  }
  work += h * w * 8;
  return 1;
}
static int o_tumble(const Img *a, Img *o, int k, int e) { /* whole objects fall in one direction and pile up */
  int h = a->h, w = a->w;
  label(a, 8, 1);
  if (!nlab || nlab > 30 || !same(a, o)) return 0;
  u8 done[31] = {0};
  for (int it = 0; it < nlab; it++) {
    int b = 0, bv = -1;
    for (int s = 0; s < h * w; s++) if (lab[s] && !done[lab[s]]) {
      int i = s / w, j = s % w, v = k == 0 ? h - i : k == 1 ? i + 1 : k == 2 ? w - j : j + 1;
      if (v > bv) { bv = v; b = lab[s]; }
    }
    done[b] = 1;
    int step = 0;
    for (;; step++) {
      int ok = 1;
      for (int s = 0; s < h * w && ok; s++) if (lab[s] == b) { int r = s / w + DI[k] * (step + 1), c = s % w + DJ[k] * (step + 1); if (!INB(a, r, c) || AT(o, r, c)) ok = 0; }
      if (!ok) break;
    }
    for (int s = 0; s < h * w; s++) if (lab[s] == b) AT(o, s / w + DI[k] * step, s % w + DJ[k] * step) = a->p[s];
    work += h * w * (step + 2);
  }
  return 1;
}
static int o_beam(const Img *a, Img *o, int k, int e) { /* a cell reaches out to another colour it sees; the rarer colour paints the path */
  int c[10];
  hist(a, c);
  if (!copy(a, o)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (AT(a, i, j)) for (int d = k ? 4 : 0; d < (k ? 8 : 4); d++) {
    int r = i + DI[d], q = j + DJ[d], n = 0, x = AT(a, i, j);
    while (INB(a, r, q) && !AT(a, r, q)) { r += DI[d]; q += DJ[d]; n++; }
    if (!n || !INB(a, r, q) || AT(a, r, q) == x || c[AT(a, r, q)] <= c[x]) continue;
    for (r -= DI[d], q -= DJ[d]; n--; r -= DI[d], q -= DJ[d]) AT(o, r, q) = x;
  }
  work += a->h * a->w * 4;
  return 1;
}
static int o_rings(const Img *a, Img *o, int k, int e) { /* nested layers: colours reversed, moved in, or moved out */
  int h = a->h, w = a->w, G = (h < w ? h : w) / 2 + (h < w ? h : w) % 2, L[MAXS], of[MAXS], n = 0;
  for (int g = 0; g < G; g++) {
    int c = AT(a, g, g);
    if (!g || c != L[n - 1]) L[n++] = c;
    of[g] = n - 1;
  }
  if (n < 2 || !same(a, o)) return 0;
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) {
    int r = i < h - 1 - i ? i : h - 1 - i, c = j < w - 1 - j ? j : w - 1 - j, t = of[r < c ? r : c];
    if (AT(a, i, j) != L[t]) return 0;
    AT(o, i, j) = L[k == 0 ? n - 1 - t : k == 1 ? (t + n - 1) % n : (t + 1) % n];
  }
  return 1;
}
static int o_wall(const Img *a, Img *o, int k, int e) { /* repeat the drawing over the whole picture, down, or across */
  int r0 = 99, r1 = -1, c0 = 99, c1 = -1;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (AT(a, i, j)) { if (i < r0) r0 = i; if (i > r1) r1 = i; if (j < c0) c0 = j; if (j > c1) c1 = j; }
  if (r1 < 0 || !same(a, o)) return 0;
  int H = r1 - r0 + 1, V = c1 - c0 + 1;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) {
    int r = i, c = j;
    if (k != 2) r = r0 + (((i - r0) % H) + H) % H;
    if (k != 1) c = c0 + (((j - c0) % V) + V) % V;
    AT(o, i, j) = AT(a, r, c);
  }
  return 1;
}
static int o_untile(const Img *a, Img *o, int k, int e) { /* one tile of a picture made of equal tiles */
  int h = a->h, w = a->w, bp = 0, bq = 0, ba = h * w;
  for (int p = 1; p <= h; p++) if (h % p == 0) for (int q = 1; q <= w; q++) if (w % q == 0 && p * q < ba) {
    int ok = 1;
    for (int s = 0; s < h * w && ok; s++) if (a->p[s] != AT(a, s / w % p, s % w % q)) ok = 0;
    if (ok) { bp = p; bq = q; ba = p * q; }
  }
  work += h * w * 4;
  return bp && sub(a, o, 0, 0, bp, bq);
}
static int o_root(const Img *a, Img *o, int k, int e) { /* compare with the original: 0 changed, 1 the rest, 2 under it, 3 its box */
  const Img *c = &CAN[e];
  int full = a->h == c->h && a->w == c->w, x = full ? 0 : a->x, y = full ? 0 : a->y, hit = 0;
  if (k == 1 && !full) { /* the original without this piece */
    if (!copy(c, o)) return 0;
    for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (AT(a, i, j) && INB(c, x + i, y + j)) AT(o, x + i, y + j) = 0;
    return 1;
  }
  if (!same(a, o)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (INB(c, x + i, y + j)) {
    int v = AT(a, i, j), u = AT(c, x + i, y + j);
    AT(o, i, j) = k == 0 ? (v != u ? v : 0) : k == 1 ? (v ? 0 : u) : k == 2 ? (v ? u : 0) : u;
    hit++;
  }
  return hit > 0;
}
static int CH, CW; /* the output size, when every example has the same one */
static int o_window(const Img *a, Img *o, int k, int e) { /* one corner of the picture, or the picture padded, at the output size */
  int h = a->h, w = a->w;
  if (!CH || (h == CH && w == CW)) return 0;
  if (k == 4) {
    if (h > CH || w > CW || !mk(o, CH, CW, a->x, a->y)) return 0;
    for (int i = 0; i < h; i++) memcpy(&AT(o, i, 0), &AT(a, i, 0), w);
    return 1;
  }
  if (k == 5) { /* stretched to fit */
    if (CH % h || CW % w || !mk(o, CH, CW, a->x, a->y)) return 0;
    for (int i = 0; i < CH; i++) for (int j = 0; j < CW; j++) AT(o, i, j) = AT(a, i / (CH / h), j / (CW / w));
    return 1;
  }
  if (k >= 6) { /* the filled cells in reading order, laid out row by row, column by column, or on every other cell */
    int n = 0;
    if (!mk(o, CH, CW, a->x, a->y)) return 0;
    for (int s = 0; s < h * w; s++) if (a->p[s]) {
      int t = k == 8 ? 2 * n : n;
      if (t >= CH * CW) return 0;
      if (k == 7) AT(o, t % CH, t / CH) = a->p[s]; else o->p[t] = a->p[s];
      n++;
    }
    return n > 0;
  }
  if (h < CH || w < CW) return 0;
  return sub(a, o, k & 2 ? h - CH : 0, k & 1 ? w - CW : 0, CH, CW);
}
static int o_step(const Img *a, Img *o, int k, int e) { /* move by its own size (0-3) or by one cell (4-7) */
  if (!copy(a, o)) return 0;
  int d = k & 3, n = k >= 4 ? 1 : d < 2 ? a->h : a->w;
  o->x += DI[d] * n; o->y += DJ[d] * n;
  return 1;
}
static int o_byco(const Img *a, Img *o, int k, int e) { /* enlarge by the number of colours or of filled cells */
  int c[10], n = 0;
  hist(a, c);
  if (k) n = a->h * a->w - c[0]; else for (int x = 1; x < 10; x++) n += c[x] > 0;
  return n >= 2 && n <= 10 && o_scale(a, o, n, e);
}
static int o_onlylines(const Img *a, Img *o, int k, int e) { /* keep only full rows and columns of one colour */
  if (!same(a, o)) return 0;
  for (int i = 0; i < a->h; i++) { int f = AT(a, i, 0) != 0; for (int j = 1; j < a->w && f; j++) if (AT(a, i, j) != AT(a, i, 0)) f = 0; if (f) for (int j = 0; j < a->w; j++) AT(o, i, j) = AT(a, i, j); }
  for (int j = 0; j < a->w; j++) { int f = AT(a, 0, j) != 0; for (int i = 1; i < a->h && f; i++) if (AT(a, i, j) != AT(a, 0, j)) f = 0; if (f) for (int i = 0; i < a->h; i++) AT(o, i, j) = AT(a, i, j); }
  return 1;
}

/* features of a cell's place and surroundings: never expanded further */
static int cap9(int v) { return v > 9 ? 9 : v; }
static int o_cont(const Img *a, Img *o, int k, int e) { /* carry the drawing on, down, right, up or left, by its smallest repeat (which may drift sideways); k >= 4: copies are spaced like its own parts */
  int d = k & 3, t = d & 1, r0 = 99, r1 = -1, c0 = 99, c1 = -1;
  int h = t ? a->w : a->h, w = t ? a->h : a->w; /* work as if carrying on downwards */
#define G(i, j) (d == 0 ? AT(a, i, j) : d == 1 ? AT(a, j, i) : d == 2 ? AT(a, h - 1 - (i), j) : AT(a, j, h - 1 - (i)))
#define S(i, j) *(d == 0 ? &AT(o, i, j) : d == 1 ? &AT(o, j, i) : d == 2 ? &AT(o, h - 1 - (i), j) : &AT(o, j, h - 1 - (i)))
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) if (G(i, j)) { if (i < r0) r0 = i; if (i > r1) r1 = i; if (j < c0) c0 = j; if (j > c1) c1 = j; }
  int n = r1 - r0 + 1, bp = 0, bs = 0;
  if (r1 < 0 || r1 == h - 1 || n < 2 || !copy(a, o)) return 0;
  if (k >= 4) {
    int gap = 99, run = 0;
    for (int i = r0; i <= r1; i++) { int f = 0; for (int j = 0; j < w; j++) f |= G(i, j); if (f) { if (run && run < gap) gap = run; run = 0; } else run++; }
    bp = n + (gap == 99 ? 1 : gap);
  } else for (int p = 1; p < n && !bp; p++) for (int q = 0; q < 2 * w - 1 && !bp; q++) {
    int s = q & 1 ? (q + 1) / 2 : -q / 2, ok = 1, seen = 0;
    if (s && p > 4) break;
    for (int i = r0; i + p <= r1 && ok; i++) for (int j = 0; j < w; j++) {
      int x = G(i, j), c = j + s;
      if (c < 0 || c >= w) { if (x && s == 0) ok = 0; continue; }
      if (G(i + p, c) != x) { ok = 0; break; }
      seen += x != 0;
    }
    if (ok && s) for (int i = r0; i + p <= r1 && ok; i++) for (int j = 0; j < w; j++) { int c = j - s; if ((c < 0 || c >= w) && G(i + p, j)) { ok = 0; break; } }
    if (ok && seen) { bp = p; bs = s; }
  }
  work += h * w * 4;
  if (!bp) return 0;
  for (int i = r1 + 1; i < h; i++) for (int j = 0; j < w; j++) {
    int m = (i - r0) / bp, r = i, c = j;
    while (r > r1) { r -= bp; c -= bs; }
    if (r < r0 || m < 1) continue;
    if (c >= 0 && c < w) S(i, j) = G(r, c);
  }
#undef G
#undef S
  return 1;
}
static int o_horn(const Img *a, Img *o, int k, int e) { /* diagonals from outer corners only: 0-3 one way, 4 \, 5 /, 6 all */
  static const int WAY[7] = {1, 2, 4, 8, 9, 6, 15};
  if (!copy(a, o)) return 0;
  for (int d = 4; d < 8; d++) if (WAY[k] >> (d - 4) & 1) for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (AT(a, i, j)) {
    int r = i + DI[d], c = j + DJ[d];
    if ((INB(a, r, j) && AT(a, r, j)) || (INB(a, i, c) && AT(a, i, c))) continue;
    for (; INB(a, r, c) && !AT(a, r, c); r += DI[d], c += DJ[d]) if (!AT(o, r, c)) AT(o, r, c) = AT(a, i, j);
  }
  return 1;
}
static int o_hit(const Img *a, Img *o, int k, int e) { /* where the other cells would hit colour k (0: the main colour) if they slid straight at it */
  int m = k ? k : major(a), any = 0;
  if (!m || !same(a, o)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (AT(a, i, j) && AT(a, i, j) != m) for (int d = 0; d < 4; d++) {
    int r = i + DI[d], c = j + DJ[d];
    while (INB(a, r, c) && !AT(a, r, c)) { r += DI[d]; c += DJ[d]; }
    if (INB(a, r, c) && AT(a, r, c) == m) { AT(o, r, c) = AT(a, i, j); any = 1; }
  }
  return any;
}
static int o_linesort(const Img *a, Img *o, int k, int e) { /* order the rows (0, 1) or columns (2, 3) by how full they are */
  int t = k >= 2, n = t ? a->w : a->h, m = t ? a->h : a->w, id[MAXS], c[MAXS];
  if (n < 2 || !same(a, o)) return 0;
  for (int i = 0; i < n; i++) { id[i] = i; c[i] = 0; for (int j = 0; j < m; j++) c[i] += (t ? AT(a, j, i) : AT(a, i, j)) != 0; }
  for (int i = 1; i < n; i++) for (int j = i; j > 0 && (k & 1 ? c[id[j]] > c[id[j - 1]] : c[id[j]] < c[id[j - 1]]); j--) { int x = id[j]; id[j] = id[j - 1]; id[j - 1] = x; }
  for (int i = 0; i < n; i++) for (int j = 0; j < m; j++) { if (t) AT(o, j, i) = AT(a, j, id[i]); else AT(o, i, j) = AT(a, id[i], j); }
  return 1;
}
static int o_bleed(const Img *a, Img *o, int k, int e) { /* blank cells cut through the colour next to them: 0 up and down, 1 sideways, 2 both */
  if (!copy(a, o)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (!AT(a, i, j)) for (int d = k == 1 ? 2 : 0; d < (k == 0 ? 2 : 4); d++) {
    int r = i + DI[d], c = j + DJ[d], x = INB(a, r, c) ? AT(a, r, c) : 0;
    for (; x && INB(a, r, c) && AT(a, r, c) == x; r += DI[d], c += DJ[d]) AT(o, r, c) = 0;
  }
  return 1;
}
static int o_flood(const Img *a, Img *o, int k, int e) { /* a blank area takes the one other colour that touches it; the main colour is the wall */
  int h = a->h, w = a->w, m = major(a), any = 0;
  if (!m || !copy(a, o)) return 0;
  memset(mark, 0, (size_t)h * w);
  for (int s = 0; s < h * w; s++) if (!a->p[s] && !mark[s]) {
    int sp = 0, n = 0, c = 0, bad = 0;
    static short cell[MAXS * MAXS];
    stk[sp++] = s; mark[s] = 1;
    while (sp) {
      int q = stk[--sp], i = q / w, j = q % w;
      cell[n++] = q;
      for (int d = 0; d < (k ? 8 : 4); d++) {
        int r = i + DI[d], y = j + DJ[d];
        if (!INB(a, r, y)) continue;
        int x = AT(a, r, y);
        if (!x) { if (!mark[r * w + y]) { mark[r * w + y] = 1; stk[sp++] = r * w + y; } }
        else if (x != m && d < 4) { if (c && c != x) bad = 1; c = x; }
      }
    }
    if (c && !bad) { any = 1; while (n) o->p[cell[--n]] = c; }
  }
  work += h * w * 4;
  return any;
}
static int o_dist(const Img *a, Img *o, int k, int e) { /* steps through blank cells to the nearest filled (k < 4) or rarest-coloured cell; k & 2: king steps; k & 1: parity */
  int h = a->h, w = a->w, m = k >= 4 ? minorc(a) : 0, hd = 0, tl = 0, dirs = k & 2 ? 8 : 4;
  static short q[MAXS * MAXS], D[MAXS * MAXS];
  if (!same(a, o)) return 0;
  for (int s = 0; s < h * w; s++) { D[s] = -1; if (m ? a->p[s] == m : a->p[s] != 0) { D[s] = 0; q[tl++] = s; } }
  while (hd < tl) {
    int s = q[hd++], i = s / w, j = s % w;
    for (int d = 0; d < dirs; d++) { int r = i + DI[d], c = j + DJ[d]; if (INB(a, r, c) && D[r * w + c] < 0 && !AT(a, r, c)) { D[r * w + c] = D[s] + 1; q[tl++] = r * w + c; } }
  }
  for (int s = 0; s < h * w; s++) if (D[s] >= 0) o->p[s] = k & 1 ? 1 + D[s] % 2 : cap9(D[s] + 1);
  work += h * w * 4;
  return tl > 0;
}
static int o_stretch(const Img *a, Img *o, int k, int e) { /* blow a small picture up to the size of the input */
  int H = CAN[e].h, V = CAN[e].w;
  if ((a->h == H && a->w == V) || H % a->h || V % a->w || !mk(o, H, V, 0, 0)) return 0;
  for (int i = 0; i < H; i++) for (int j = 0; j < V; j++) AT(o, i, j) = AT(a, i / (H / a->h), j / (V / a->w));
  return 1;
}
static int o_middle(const Img *a, Img *o, int k, int e) { /* k < 3: every other object moves to the middle of its gap between walls of the main colour (or the edge); k >= 3: every other colour is centred on the main colour */
  int h = a->h, w = a->w, m = major(a), moved = 0, way = k % 3;
  static u8 t[MAXS * MAXS];
  if (!m || !same(a, o)) return 0;
  Img b = *a;
  for (int s = 0; s < h * w; s++) { t[s] = a->p[s] == m ? 0 : a->p[s]; if (a->p[s] == m) o->p[s] = m; }
  b.p = t;
  if (k < 3) { label(&b, 8, 1); if (!nlab || nlab > 30) return 0; }
  int R0 = 99, R1 = -1, C0 = 99, C1 = -1;
  for (int s = 0; s < h * w; s++) if (a->p[s] == m) { int i = s / w, j = s % w; if (i < R0) R0 = i; if (i > R1) R1 = i; if (j < C0) C0 = j; if (j > C1) C1 = j; }
  for (int q = 1; q <= (k < 3 ? nlab : 9); q++) {
    int di = 0, dj = 0, r0 = 99, r1 = -1, c0 = 99, c1 = -1, room[4] = {99, 99, 99, 99};
#define MINE(s) (k < 3 ? lab[s] == q : t[s] == q)
    for (int s = 0; s < h * w; s++) if (MINE(s)) {
      int i = s / w, j = s % w;
      if (i < r0) r0 = i;
      if (i > r1) r1 = i;
      if (j < c0) c0 = j;
      if (j > c1) c1 = j;
      if (k < 3) for (int d = 0; d < 4; d++) { int r = i + DI[d], c = j + DJ[d], g = 0; while (INB(a, r, c) && AT(a, r, c) != m) { r += DI[d]; c += DJ[d]; g++; } if (g < room[d]) room[d] = g; }
    }
    if (r1 < 0) continue;
    if (k < 3) {
      if (way != 0) { if ((room[1] - room[0]) % 2) return 0; di = (room[1] - room[0]) / 2; }
      if (way != 1) { if ((room[3] - room[2]) % 2) return 0; dj = (room[3] - room[2]) / 2; }
    } else {
      if (way != 0) { if ((R0 + R1 - r0 - r1) % 2) return 0; di = (R0 + R1 - r0 - r1) / 2; }
      if (way != 1) { if ((C0 + C1 - c0 - c1) % 2) return 0; dj = (C0 + C1 - c0 - c1) / 2; }
    }
    moved |= di || dj;
    for (int s = 0; s < h * w; s++) if (MINE(s)) { int i = s / w + di, j = s % w + dj; if (INB(o, i, j)) AT(o, i, j) = t[s]; }
#undef MINE
  }
  work += h * w * 8;
  return moved;
}
static int o_legend(const Img *a, Img *o, int k, int e) { /* two-cell keys (first colour, second colour) that stand alone say how to recolour the rest */
  int h = a->h, w = a->w, to[10] = {0}, n = 0;
  static u8 key[MAXS * MAXS];
  memset(key, 0, (size_t)h * w);
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) if (AT(a, i, j)) for (int d = 1; d < 4; d += 2) {
    int r = i + DI[d], c = j + DJ[d], alone = 1;
    if (!INB(a, r, c) || !AT(a, r, c) || AT(a, r, c) == AT(a, i, j)) continue;
    for (int z = 0; z < 4; z++) {
      int x = i + DI[z], y = j + DJ[z];
      if (INB(a, x, y) && AT(a, x, y) && !(x == r && y == c)) alone = 0;
      x = r + DI[z]; y = c + DJ[z];
      if (INB(a, x, y) && AT(a, x, y) && !(x == i && y == j)) alone = 0;
    }
    if (!alone) continue;
    int x = k ? AT(a, r, c) : AT(a, i, j), y = k ? AT(a, i, j) : AT(a, r, c);
    if (to[x] && to[x] != y) return 0;
    to[x] = y; n++;
    key[i * w + j] = key[r * w + c] = 1;
  }
  if (!n || !copy(a, o)) return 0;
  for (int s = 0; s < h * w; s++) if (!key[s] && to[a->p[s]]) o->p[s] = to[a->p[s]];
  return 1;
}
static int o_bounce(const Img *a, Img *o, int k, int e) { /* a zigzag from every cell: up, down, left, right (k / 2), starting to one side or the other */
  static const int UI[4] = {-1, 1, 0, 0}, UJ[4] = {0, 0, -1, 1};
  if (!copy(a, o)) return 0;
  for (int s = 0; s < a->h * a->w; s++) if (a->p[s]) {
    int d = k / 2, side = k & 1 ? 1 : -1, i = s / a->w, j = s % a->w;
    for (int g = 0; g < 60; g++) {
      int ni = i + UI[d] + (d >= 2 ? side : 0), nj = j + UJ[d] + (d < 2 ? side : 0);
      if (d < 2 ? nj < 0 || nj >= a->w : ni < 0 || ni >= a->h) { side = -side; ni = i + UI[d] + (d >= 2 ? side : 0); nj = j + UJ[d] + (d < 2 ? side : 0); }
      if (!INB(a, ni, nj)) break;
      i = ni; j = nj;
      if (!AT(a, i, j)) AT(o, i, j) = a->p[s];
    }
  }
  return 1;
}
static int o_place(const Img *a, Img *o, int k, int e) {
  if (!same(a, o)) return 0;
  int h = a->h, w = a->w;
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) {
    int r = i < h - 1 - i ? i : h - 1 - i, c = j < w - 1 - j ? j : w - 1 - j, g = r < c ? r : c, v = 0;
    switch (k) {
      case 0: v = i % 2; break;
      case 1: v = j % 2; break;
      case 2: v = (i + j) % 2; break;
      case 3: v = i % 3; break;
      case 4: v = j % 3; break;
      case 5: v = (i + j) % 3; break;
      case 6: v = g % 2; break;
      case 7: v = g; break;
      case 8: v = i == j; break;
      case 9: v = i + j == w - 1; break;
      case 10: v = i; break;
      case 11: v = j; break;
      case 12: v = h - 1 - i; break;
      case 13: v = w - 1 - j; break;
      case 14: v = (h - 1 - i) % 2; break;
      case 15: v = (w - 1 - j) % 2; break;
    }
    AT(o, i, j) = cap9(v + 1);
  }
  return 1;
}
static int o_next(const Img *a, Img *o, int k, int e) { /* the colour of one neighbour */
  if (!same(a, o)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) { int r = i + DI[k], c = j + DJ[k]; if (INB(a, r, c)) AT(o, i, j) = AT(a, r, c); }
  return 1;
}
static int o_look(const Img *a, Img *o, int k, int e) { /* the first colour seen in one direction */
  if (!same(a, o)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) {
    int r = i + DI[k], c = j + DJ[k];
    while (INB(a, r, c) && !AT(a, r, c)) { r += DI[k]; c += DJ[k]; }
    if (INB(a, r, c)) AT(o, i, j) = AT(a, r, c);
  }
  work += a->h * a->w * 2;
  return 1;
}
static int o_near(const Img *a, Img *o, int k, int e) { /* how many neighbours, or cells in the line, are filled */
  if (!same(a, o)) return 0;
  int h = a->h, w = a->w, R[MAXS] = {0}, C[MAXS] = {0}, mr = 0, mc = 0;
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) if (AT(a, i, j)) { R[i]++; C[j]++; }
  for (int i = 0; i < h; i++) if (R[i] > mr) mr = R[i];
  for (int j = 0; j < w; j++) if (C[j] > mc) mc = C[j];
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) {
    int v = 0;
    if (k < 4) for (int d = k == 2 ? 4 : 0; d < (k == 0 ? 4 : 8); d++) {
      int r = i + DI[d], c = j + DJ[d];
      if (INB(a, r, c) && (k == 3 ? AT(a, r, c) == AT(a, i, j) : AT(a, r, c) != 0)) v++;
    }
    if (k == 4) v = R[i];
    if (k == 5) v = C[j];
    if (k == 6) v = R[i] == mr;
    if (k == 7) v = C[j] == mc;
    if (k == 8) v = R[i] == w;
    if (k == 9) v = C[j] == h;
    if (k == 10) v = (R[i] > 0) + 2 * (C[j] > 0);
    AT(o, i, j) = cap9(v + 1);
  }
  work += h * w * 4;
  return 1;
}

static int o_beside(const Img *a, Img *o, int k, int e) { /* cells next to colour k (1-9), or diagonal to it (11-19) */
  if (!same(a, o)) return 0;
  int c = k % 10, lo = k > 10 ? 4 : 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (AT(a, i, j) != c)
    for (int d = lo; d < lo + 4; d++) { int r = i + DI[d], q = j + DJ[d]; if (INB(a, r, q) && AT(a, r, q) == c) { AT(o, i, j) = c; break; } }
  return 1;
}
static int o_tip(const Img *a, Img *o, int k, int e) { /* blank cells that touch something only at a corner; 0-3 say which corner, 4 any */
  if (!same(a, o)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (!AT(a, i, j)) for (int d = 4; d < 8; d++) if (k == 4 || d == 4 + k) {
    int r = i + DI[d], c = j + DJ[d];
    if (INB(a, r, c) && AT(a, r, c) && !AT(a, r, j) && !AT(a, i, c)) AT(o, i, j) = AT(a, r, c);
  }
  return 1;
}
static int o_sees(const Img *a, Img *o, int k, int e) { /* 0: the only other colour in sight along the row and column; 1: how many of the four sides are blocked */
  if (!same(a, o)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) {
    int f = 0, n = 0, mix_ = 0;
    for (int d = 0; d < 4; d++) {
      int r = i + DI[d], c = j + DJ[d];
      while (INB(a, r, c) && !AT(a, r, c)) { r += DI[d]; c += DJ[d]; }
      if (!INB(a, r, c)) continue;
      n++;
      int x = AT(a, r, c);
      if (x != AT(a, i, j)) { if (f && f != x) mix_ = 1; f = x; }
    }
    AT(o, i, j) = k ? n + 1 : mix_ ? 0 : f;
  }
  work += a->h * a->w * 8;
  return 1;
}

/* ---- one picture in, a list out ----------------------------------------- */

static int s_objects(const Img *a, Img *o, int k, int e) { /* bit 0: corners join; bit 1: colours mix; bit 2: keep the whole box */
  int h = a->h, w = a->w;
  label(a, k & 1 ? 8 : 4, k & 2);
  if (!nlab || nlab > MAXL) return 0;
  int n = nlab;
  static short r0[MAXL + 1], r1[MAXL + 1], c0[MAXL + 1], c1[MAXL + 1];
  for (int q = 1; q <= n; q++) { r0[q] = c0[q] = 99; r1[q] = c1[q] = -1; }
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) {
    int q = lab[i * w + j];
    if (!q) continue;
    if (i < r0[q]) r0[q] = i;
    if (i > r1[q]) r1[q] = i;
    if (j < c0[q]) c0[q] = j;
    if (j > c1[q]) c1[q] = j;
  }
  for (int q = 1; q <= n; q++) {
    Img *b = &o[q - 1];
    if (!mk(b, r1[q] - r0[q] + 1, c1[q] - c0[q] + 1, a->x + r0[q], a->y + c0[q])) return 0;
    for (int i = 0; i < b->h; i++) for (int j = 0; j < b->w; j++) {
      int s = (r0[q] + i) * w + c0[q] + j;
      if (k & 4 || lab[s] == q) AT(b, i, j) = a->p[s];
    }
  }
  return n;
}
static int s_colours(const Img *a, Img *o, int k, int e) { /* one picture per colour, most common first */
  int c[10], n = 0;
  hist(a, c);
  for (;;) {
    int b = 0;
    for (int x = 1; x < 10; x++) if (c[x] && (!b || c[x] > c[b])) b = x;
    if (!b) break;
    if (!o_keep(a, &o[n], b, e)) return 0;
    if (k) { Img t = o[n]; if (!o_crop(&t, &o[n], 0, e)) return 0; }
    n++; c[b] = 0;
  }
  return n;
}
static int s_lines(const Img *a, Img *o, int k, int e) {
  int n = k ? a->w : a->h;
  if (n < 2) return 0;
  for (int s = 0; s < n; s++) if (!(k ? sub(a, &o[s], 0, s, a->h, 1) : sub(a, &o[s], s, 0, 1, a->w))) return 0;
  return n;
}
static int s_cells(const Img *a, Img *o, int k, int e) { /* cut along solid lines (0) or blank lines (1) */
  int h = a->h, w = a->w, n = 0, sr[MAXS + 2], sc[MAXS + 2], nr = 0, nc = 0;
  sr[nr++] = -1; sc[nc++] = -1;
  int line = 0;
  if (!k) { /* the separator colour: a full row or column of one colour */
    int c[10] = {0};
    for (int i = 0; i < h; i++) { int x = AT(a, i, 0), f = x != 0; for (int j = 1; j < w && f; j++) if (AT(a, i, j) != x) f = 0; if (f) c[x]++; }
    for (int j = 0; j < w; j++) { int x = AT(a, 0, j), f = x != 0; for (int i = 1; i < h && f; i++) if (AT(a, i, j) != x) f = 0; if (f) c[x]++; }
    for (int x = 1; x < 10; x++) if (c[x] > c[line]) line = x;
    if (!line) return 0;
  }
  for (int i = 0; i < h; i++) { int f = 1; for (int j = 0; j < w && f; j++) if (AT(a, i, j) != line) f = 0; if (f) sr[nr++] = i; }
  for (int j = 0; j < w; j++) { int f = 1; for (int i = 0; i < h && f; i++) if (AT(a, i, j) != line) f = 0; if (f) sc[nc++] = j; }
  if (nr + nc == 2) return 0;
  sr[nr++] = h; sc[nc++] = w;
  for (int i = 0; i + 1 < nr; i++) for (int j = 0; j + 1 < nc; j++) {
    int hh = sr[i + 1] - sr[i] - 1, ww = sc[j + 1] - sc[j] - 1;
    if (hh < 1 || ww < 1) continue;
    if (n >= MAXL || !sub(a, &o[n], sr[i] + 1, sc[j] + 1, hh, ww)) return 0;
    n++;
  }
  return n >= 2 ? n : 0;
}
static int s_equal(const Img *a, Img *o, int k, int e) { /* equal parts: 2 or 3 across, 2 or 3 down, or squares */
  int h = a->h, w = a->w, n, down;
  if (k == 4) { if (h == w) return 0; down = h > w; n = down ? h / w : w / h; if ((down ? n * w : n * h) != (down ? h : w)) return 0; }
  else { n = 2 + (k & 1); down = k >> 1; if ((down ? h : w) % n) return 0; }
  if (n > MAXL) return 0;
  for (int s = 0; s < n; s++) if (!(down ? sub(a, &o[s], s * (h / n), 0, h / n, w) : sub(a, &o[s], 0, s * (w / n), h, w / n))) return 0;
  return n;
}
static int s_frames(const Img *a, Img *o, int k, int e) { /* boxes drawn in one colour; k = 1 returns what is inside */
  int h = a->h, w = a->w, n = 0;
  for (int i = 0; i + 2 < h; i++) for (int j = 0; j + 2 < w; j++) {
    int c = AT(a, i, j);
    if (!c || (i && AT(a, i - 1, j) == c && AT(a, i - 1, j + 1) == c) || (j && AT(a, i, j - 1) == c && AT(a, i + 1, j - 1) == c)) continue;
    int r = i, q = j;
    while (q + 1 < w && AT(a, i, q + 1) == c) q++;
    while (r + 1 < h && AT(a, r + 1, j) == c) r++;
    if (r - i < 2 || q - j < 2) continue;
    int ok = 1, blank = 0;
    for (int x = i; x <= r && ok; x++) if (AT(a, x, q) != c) ok = 0;
    for (int y = j; y <= q && ok; y++) if (AT(a, r, y) != c) ok = 0;
    if (!ok) continue;
    for (int x = i + 1; x < r; x++) for (int y = j + 1; y < q; y++) if (AT(a, x, y) != c) blank = 1;
    if (!blank) continue;
    if (n >= MAXL || !(k ? sub(a, &o[n], i + 1, j + 1, r - i - 1, q - j - 1) : sub(a, &o[n], i, j, r - i + 1, q - j + 1))) return 0;
    n++;
  }
  return n;
}

/* ---- properties of one element of a list -------------------------------- */

static int s_marked(const Img *a, Img *o, int k, int e) { /* boxes whose four corners are cells of one colour, with no more of it along the sides; largest first */
  int h = a->h, w = a->w, n = 0, id[MAXL];
  Img t[MAXL];
  for (int i = 0; i + 2 < h; i++) for (int j = 0; j + 2 < w; j++) {
    int c = AT(a, i, j);
    if (!c) continue;
    for (int q = j + 1; q < w; q++) {
      if (AT(a, i, q) != c) continue;
      if (q == j + 1) break;
      for (int r = i + 1; r < h; r++) {
        int x = AT(a, r, j) == c, y = AT(a, r, q) == c;
        if (!x && !y) continue;
        if (!x || !y || r == i + 1) break;
        int ok = 1;
        for (int z = j + 1; z < q && ok; z++) ok = AT(a, r, z) != c;
        if (ok) { if (n >= MAXL) return 0; t[n].x = i; t[n].y = j; t[n].h = r - i + 1; t[n].w = q - j + 1; id[n] = n; n++; }
        break;
      }
      break;
    }
  }
  work += h * w * 2;
  for (int i = 1; i < n; i++) for (int j = i; j > 0 && t[id[j]].h * t[id[j]].w > t[id[j - 1]].h * t[id[j - 1]].w; j--) { int x = id[j]; id[j] = id[j - 1]; id[j - 1] = x; }
  for (int i = 0; i < n; i++) { const Img *b = &t[id[i]]; if (!sub(a, &o[i], b->x + k, b->y + k, b->h - 2 * k, b->w - 2 * k)) return 0; }
  return n;
}
enum { P_CELLS, P_BOX, P_H, P_W, P_COLS, P_HOLES, P_GAPS, P_TOP, P_LEFT, P_EDGE, P_SYMH, P_SYMV, P_SOLID, P_ODD, P_SAMESHAPE, P_SAMECOL, P_LONG, P_COLOUR, P_SQUARE, P_TALL, P_INSIDE, P_TOUCH, P_HAS, NPROP = P_HAS + 10 };
static const char *PNAME[NPROP] = {"cells", "box", "height", "width", "colours", "holes", "gaps", "top", "left", "touches edge", "mirror", "flip", "solid", "odd cells", "same shape", "same colour", "length", "colour", "square", "tall", "inside", "touching", "of 0", "of 1", "of 2", "of 3", "of 4", "of 5", "of 6", "of 7", "of 8", "of 9"};

static int same_shape(const Img *a, const Img *b) {
  if (a->h != b->h || a->w != b->w) return 0;
  for (int s = 0; s < a->h * a->w; s++) if (!a->p[s] != !b->p[s]) return 0;
  return 1;
}
static int prop(const Img *l, int n, int i, int p, int e) {
  const Img *a = &l[i];
  int c[10], v = 0, N = a->h * a->w;
  work += N / 2 + 2;
  switch (p) {
    case P_BOX: return N;
    case P_H: return a->h;
    case P_W: return a->w;
    case P_LONG: return a->h > a->w ? a->h : a->w;
    case P_TOP: return a->x;
    case P_LEFT: return a->y;
    case P_EDGE: return a->x <= 0 || a->y <= 0 || a->x + a->h >= CAN[e].h || a->y + a->w >= CAN[e].w;
    case P_SAMESHAPE: for (int j = 0; j < n; j++) v += same_shape(a, &l[j]); work += n * N / 4; return v;
    case P_SAMECOL: { int m = major(a); for (int j = 0; j < n; j++) v += major(&l[j]) == m; return v; }
    case P_COLOUR: return major(a);
    case P_TALL: return a->h > a->w ? 2 : a->h < a->w;
    case P_INSIDE: case P_TOUCH: { /* closed in by something in the original; next to something else in the original */
      const Img *z = &CAN[e];
      if (p == P_INSIDE) outside(z, 4);
      for (int r = 0; r < a->h; r++) for (int q = 0; q < a->w; q++) if (AT(a, r, q)) for (int d = 0; d < (p == P_INSIDE ? 4 : 8); d++) {
        int x = a->x + r + DI[d], y = a->y + q + DJ[d];
        if (p == P_INSIDE) { if (!INB(z, x, y) || mark[x * z->w + y]) return 0; }
        else if (INB(z, x, y) && AT(z, x, y) && !(INB(a, r + DI[d], q + DJ[d]) && AT(a, r + DI[d], q + DJ[d]))) return 1;
      }
      return p == P_INSIDE;
    }
    case P_SYMH: for (int r = 0; r < a->h; r++) for (int q = 0; q < a->w / 2; q++) if (AT(a, r, q) != AT(a, r, a->w - 1 - q)) return 0; return 1;
    case P_SYMV: for (int r = 0; r < a->h / 2; r++) for (int q = 0; q < a->w; q++) if (AT(a, r, q) != AT(a, a->h - 1 - r, q)) return 0; return 1;
    case P_HOLES: {
      int h = a->h, w = a->w;
      outside(a, 4);
      for (int s = 0; s < N; s++) if (!a->p[s] && !mark[s]) {
        int sp = 0; v++; mark[s] = 1; stk[sp++] = s;
        while (sp) { int q = stk[--sp], x = q / w, y = q % w; for (int d = 0; d < 4; d++) { int r = x + DI[d], t = y + DJ[d]; if (INB(a, r, t) && !AT(a, r, t) && !mark[r * w + t]) { mark[r * w + t] = 1; stk[sp++] = r * w + t; } } }
      }
      (void)h;
      return v;
    }
  }
  hist(a, c);
  if (p >= P_HAS) return c[p - P_HAS];
  if (p == P_SQUARE) return a->h == a->w && c[0] == 0;
  if (p == P_CELLS) return N - c[0];
  if (p == P_GAPS) return c[0];
  if (p == P_SOLID) return c[0] == 0;
  if (p == P_COLS) { for (int x = 1; x < 10; x++) v += c[x] > 0; return v; }
  if (p == P_ODD) { int m = major(a); return N - c[0] - (m ? c[m] : 0); }
  return 0;
}

/* ---- a list in, a picture out ------------------------------------------- */

static int p_pick(const Img *l, int n, Img *o, int k, int e) { /* the only element with the largest or smallest value */
  int p = k >> 1, lo = k & 1, b = -1, bv = 0, tie = 0;
  if (n < 2) return 0;
  for (int i = 0; i < n; i++) {
    int v = prop(l, n, i, p, e);
    if (lo) v = -v;
    if (b < 0 || v > bv) { b = i; bv = v; tie = 0; } else if (v == bv) tie = 1;
  }
  return !tie && copy(&l[b], o);
}
static int p_lone(const Img *l, int n, Img *o, int k, int e) { /* the only element whose value no other shares; k = 4: the commonest */
  if (n < 3 && k < 4) return 0;
  if (n < 2) return 0;
  int hit = -1, cnt = 0, best = 0;
  static const int PR[5] = {P_SAMESHAPE, P_SAMECOL, P_CELLS, P_HOLES, P_SAMESHAPE};
  int v[MAXL];
  for (int i = 0; i < n; i++) v[i] = prop(l, n, i, PR[k], e);
  for (int i = 0; i < n; i++) {
    if (k == 4) { if (v[i] > best) { best = v[i]; hit = i; } continue; }
    int m = 0;
    if (k < 2) m = v[i]; else for (int j = 0; j < n; j++) m += v[j] == v[i];
    if (m == 1) { hit = i; cnt++; }
  }
  if (k == 4 ? best < 2 : cnt != 1) return 0;
  return copy(&l[hit], o);
}
static int p_nth(const Img *l, int n, Img *o, int k, int e) {
  int i = k == 9 ? n / 2 : k < 0 ? n + k : k;
  if (k == 9 && n % 2 == 0) return 0;
  return i >= 0 && i < n && copy(&l[i], o);
}
static int p_join(const Img *l, int n, Img *o, int k, int e) { /* 0: back on the canvas; 1: side by side; 2: stacked; 3: diagonal; 4: overlaid, last on top; 5: first on top; 6, 7: the overlay, or the first, stamped everywhere */
  if (k == 0 || k == 9) {
    if (!mk(o, CAN[e].h, CAN[e].w, 0, 0)) return 0;
    int id[MAXL];
    for (int q = 0; q < n; q++) id[q] = q;
    if (k == 9) for (int i = 1; i < n; i++) for (int j = i; j > 0 && l[id[j]].h * l[id[j]].w > l[id[j - 1]].h * l[id[j - 1]].w; j--) { int x = id[j]; id[j] = id[j - 1]; id[j - 1] = x; }
    for (int u = 0; u < n; u++) for (int q = id[u], i = 0; i < l[q].h; i++) for (int j = 0; j < l[q].w; j++) {
      int r = l[q].x + i, c = l[q].y + j;
      if (AT(&l[q], i, j) && INB(o, r, c)) AT(o, r, c) = AT(&l[q], i, j);
    }
    return 1;
  }
  if (n < 2) return 0;
  if (k == 6 || k == 7) {
    if (!mk(o, CAN[e].h, CAN[e].w, 0, 0)) return 0;
    static u8 u[MAXS * MAXS];
    int h = l[0].h, w = l[0].w;
    memset(u, 0, (size_t)h * w);
    for (int q = 0; q < (k == 6 ? n : 1); q++) { if (l[q].h != h || l[q].w != w) return 0; for (int s = 0; s < h * w; s++) if (l[q].p[s] && !u[s]) u[s] = l[q].p[s]; }
    for (int q = 0; q < n; q++) { if (l[q].h != h || l[q].w != w) return 0; for (int s = 0; s < h * w; s++) if (u[s] && INB(o, l[q].x + s / w, l[q].y + s % w)) AT(o, l[q].x + s / w, l[q].y + s % w) = u[s]; }
    return 1;
  }
  int H = 0, W = 0;
  if (k == 8) { /* the largest at the bottom, every part centred */
    int id[MAXL];
    for (int q = 0; q < n; q++) { id[q] = q; if (l[q].h > H) H = l[q].h; if (l[q].w > W) W = l[q].w; }
    for (int i = 1; i < n; i++) for (int j = i; j > 0 && l[id[j]].h * l[id[j]].w > l[id[j - 1]].h * l[id[j - 1]].w; j--) { int x = id[j]; id[j] = id[j - 1]; id[j - 1] = x; }
    if (!mk(o, H, W, l[0].x, l[0].y)) return 0;
    for (int u = 0; u < n; u++) {
      const Img *b = &l[id[u]];
      if ((H - b->h) % 2 || (W - b->w) % 2) return 0;
      for (int i = 0; i < b->h; i++) for (int j = 0; j < b->w; j++) if (AT(b, i, j)) AT(o, (H - b->h) / 2 + i, (W - b->w) / 2 + j) = AT(b, i, j);
    }
    return 1;
  }
  for (int q = 0; q < n; q++) {
    if (k == 1) { if (q && l[q].h != l[0].h) return 0; W += l[q].w; H = l[0].h; }
    if (k == 2) { if (q && l[q].w != l[0].w) return 0; H += l[q].h; W = l[0].w; }
    if (k == 3) { H += l[q].h; W += l[q].w; }
    if (k >= 4) { if (l[q].h != l[0].h || l[q].w != l[0].w) return 0; H = l[0].h; W = l[0].w; }
  }
  if (!mk(o, H, W, l[0].x, l[0].y)) return 0;
  int r = 0, c = 0;
  for (int q = 0; q < n; q++) {
    for (int i = 0; i < l[q].h; i++) for (int j = 0; j < l[q].w; j++) if (AT(&l[q], i, j) && (k != 5 || !AT(o, r + i, c + j))) AT(o, r + i, c + j) = AT(&l[q], i, j);
    if (k == 1 || k == 3) c += l[q].w;
    if (k == 2 || k == 3) r += l[q].h;
  }
  return 1;
}
static int p_paint(const Img *l, int n, Img *o, int k, int e) { /* every object painted with one of its own numbers */
  static const int PR[] = {P_CELLS, P_H, P_W, P_COLS, P_HOLES, P_EDGE, P_SYMH, P_SYMV, P_SOLID, P_SAMESHAPE, P_LONG, P_SAMECOL, P_CELLS, P_CELLS, P_LEFT, P_TOP, P_H, P_W, P_HOLES, P_ODD, P_TALL, P_INSIDE, P_TOUCH};
  if (n < 2 || !mk(o, CAN[e].h, CAN[e].w, 0, 0)) return 0;
  int v[MAXL], p = PR[k];
  for (int q = 0; q < n; q++) v[q] = prop(l, n, q, p, e);
  for (int q = 0; q < n; q++) {
    int x = v[q] + (p == P_COLS || p == P_HOLES || p == P_EDGE || p == P_SYMH || p == P_SYMV || p == P_SOLID || p == P_ODD || p == P_TALL || p == P_INSIDE || p == P_TOUCH);
    if (k >= 12 && k <= 18) { /* rank instead of value */
      int seen[MAXL], ns = 0;
      for (int j = 0; j < n; j++) { int d = k == 13 || k == 14 || k == 15 ? v[j] < v[q] : v[j] > v[q]; if (d) { int f = 0; for (int t = 0; t < ns; t++) f |= seen[t] == v[j]; if (!f) seen[ns++] = v[j]; } }
      x = ns + 1;
    }
    x = cap9(x);
    for (int i = 0; i < l[q].h; i++) for (int j = 0; j < l[q].w; j++) if (AT(&l[q], i, j) && INB(o, l[q].x + i, l[q].y + j)) AT(o, l[q].x + i, l[q].y + j) = x;
  }
  return 1;
}
static int p_count(const Img *l, int n, Img *o, int k, int e) { /* a bar or a diagonal as long as the list */
  int c = major(&l[0]);
  if (!c || !mk(o, k == 1 ? 1 : n, k == 0 ? 1 : n, l[0].x, l[0].y)) return 0;
  for (int i = 0; i < n; i++) { if (k == 0) AT(o, i, 0) = c; if (k == 1) AT(o, 0, i) = c; if (k == 2) AT(o, i, i) = c; }
  return 1;
}

static int p_local(const Img *l, int n, Img *o, int k, int e) { /* cells numbered from their own object's corner (k < 8), or by a number of their object */
  if (!mk(o, CAN[e].h, CAN[e].w, 0, 0)) return 0;
  int cells[MAXL], most = 0, least = 1 << 20;
  if (k >= 10) for (int q = 0; q < n; q++) { cells[q] = 0; for (int s = 0; s < l[q].h * l[q].w; s++) cells[q] += l[q].p[s] != 0; if (cells[q] > most) most = cells[q]; if (cells[q] < least) least = cells[q]; }
  for (int q = 0; q < n; q++) {
    int h = l[q].h, w = l[q].w, own = 0;
    if (k == 8) own = h % 2;
    if (k == 9) own = w % 2;
    if (k == 10) own = cells[q] % 2;
    if (k == 11) own = q; /* from here on every cell of the element's box is numbered */
    if (k == 12 || k == 13) for (int t = 0; t < n; t++) {
      int a = k == 12 ? l[t].x : l[t].y, f = a < (k == 12 ? l[q].x : l[q].y);
      for (int u = 0; u < t && f; u++) if ((k == 12 ? l[u].x : l[u].y) == a) f = 0;
      own += f;
    }
    if (k == 14) own = cells[q];
    if (k == 15) own = prop(l, n, q, P_COLS, e);
    if (k == 16) own = cells[q] == most;
    if (k == 17) own = cells[q] == least;
    for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) if (INB(o, l[q].x + i, l[q].y + j) && (AT(&l[q], i, j) || k >= 11)) {
      int r = i < h - 1 - i ? i : h - 1 - i, c = j < w - 1 - j ? j : w - 1 - j, v = own;
      switch (k) {
        case 0: v = i % 2; break;
        case 1: v = j % 2; break;
        case 2: v = (i + j) % 2; break;
        case 3: v = r < c ? r : c; break;
        case 4: v = i; break;
        case 5: v = j; break;
        case 6: v = h - 1 - i; break;
        case 7: v = w - 1 - j; break;
      }
      AT(o, l[q].x + i, l[q].y + j) = cap9(v + 1);
    }
  }
  return 1;
}
static int p_matrix(const Img *l, int n, Img *o, int k, int e) { /* one cell per element, laid out like the elements */
  int X[MAXL], Z[MAXL], nx = 0, nz = 0;
  if (n < 2) return 0;
  for (int q = 0; q < n; q++) {
    int f = 0, g = 0;
    for (int t = 0; t < nx; t++) f |= X[t] == l[q].x;
    for (int t = 0; t < nz; t++) g |= Z[t] == l[q].y;
    if (!f) X[nx++] = l[q].x;
    if (!g) Z[nz++] = l[q].y;
  }
  if (nx * nz > 4 * n || !mk(o, nx, nz, l[0].x, l[0].y)) return 0;
  for (int q = 0; q < n; q++) {
    int r = 0, c = 0;
    for (int t = 0; t < nx; t++) r += X[t] < l[q].x;
    for (int t = 0; t < nz; t++) c += Z[t] < l[q].y;
    AT(o, r, c) = k == 0 ? major(&l[q]) : k == 3 ? minorc(&l[q]) : cap9(prop(l, n, q, k == 1 ? P_CELLS : P_COLS, e));
  }
  return 1;
}
static int p_hist(const Img *l, int n, Img *o, int k, int e) { /* a bar per element, as long as its number of cells */
  int m = 0, v[MAXL];
  if (n < 2) return 0;
  for (int q = 0; q < n; q++) { v[q] = prop(l, n, q, P_CELLS, e); if (v[q] > m) m = v[q]; }
  if (!mk(o, k == 2 ? n : m, k == 2 ? m : n, l[0].x, l[0].y)) return 0;
  for (int q = 0; q < n; q++) for (int t = 0; t < v[q]; t++) *(k == 0 ? &AT(o, t, q) : k == 1 ? &AT(o, m - 1 - t, q) : &AT(o, q, t)) = major(&l[q]);
  return 1;
}
static int p_prod(const Img *l, int n, Img *o, int k, int e) { /* two parts: copies of one laid out by the other */
  if (n != 2) return 0;
  const Img *a = &l[k & 1], *b = &l[1 - (k & 1)];
  if (!mk(o, a->h * b->h, a->w * b->w, a->x, a->y)) return 0;
  for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) for (int r = 0; r < b->h; r++) for (int c = 0; c < b->w; c++) {
    int x = AT(a, i, j), y = AT(b, r, c);
    AT(o, i * b->h + r, j * b->w + c) = x && y ? (k >= 2 ? y : x) : 0;
  }
  return 1;
}
static int l_order(const Img *l, int n, Img *o, int k, int e) { /* 0: without the first; 1: without the last; 2: reversed */
  if (n < 2) return 0;
  int m = 0;
  for (int q = 0; q < n; q++) if (k == 2 ? 1 : k == 0 ? q > 0 : q < n - 1) o[m++] = l[k == 2 ? n - 1 - q : q];
  return m;
}

/* ---- a list in, a list out ---------------------------------------------- */

static int l_filter(const Img *l, int n, Img *o, int k, int e) {
  int p = k / 6, m = k % 6, v[MAXL], hi = -(1 << 20), lo = 1 << 20, t = 0;
  if (n < 2) return 0;
  for (int i = 0; i < n; i++) { v[i] = prop(l, n, i, p, e); if (v[i] > hi) hi = v[i]; if (v[i] < lo) lo = v[i]; }
  if (hi == lo && m < 4) return 0;
  for (int i = 0; i < n; i++) {
    int s = 0, keep;
    if (m >= 4) for (int j = 0; j < n; j++) s += v[j] == v[i];
    keep = m == 0 ? v[i] == hi : m == 1 ? v[i] == lo : m == 2 ? v[i] != hi : m == 3 ? v[i] != lo : m == 4 ? s == 1 : s > 1;
    if (keep) o[t++] = l[i];
  }
  return t < n ? t : 0;
}
static int l_sort(const Img *l, int n, Img *o, int k, int e) {
  int p = k >> 1, v[MAXL], u[MAXL] = {0};
  if (n < 2) return 0;
  for (int i = 0; i < n; i++) v[i] = k & 1 ? -prop(l, n, i, p, e) : prop(l, n, i, p, e);
  for (int t = 0; t < n; t++) { int b = -1; for (int i = 0; i < n; i++) if (!u[i] && (b < 0 || v[i] < v[b])) b = i; u[b] = 1; o[t] = l[b]; }
  return n;
}

/* ---- the operation table ------------------------------------------------- */

typedef int (*FnII)(const Img *, Img *, int, int);
typedef int (*FnLI)(const Img *, int, Img *, int, int);
enum { II, IL, LI, LL };
/* on: 1 = whole pictures, 2 = each element of a list. term: never expanded.
 * num: its values are numbers, not colours. grow: useless when output size =
 * input size. bc: a single cell that can stand for a colour or number anywhere. */
typedef struct { char name[40]; u8 kind, on, term, num, col, grow, bc; short cost, k, w[2], t[2]; FnII f; FnLI g; } Op; /* w: cost on same-size and on other puzzles; t: extra when only a test uses it */
static Op ops[700];
static int nops, opwin;
/* what the parts of a rule cost: a case, a colour test, a number test, a fixed colour, naming one more colour,
 * a map entry, a table entry, a copying table entry, a map, a table, a picture, a negation, a case only one example shows */
enum { W_CASE, W_IS, W_NUM, W_FIXED, W_COLOUR, W_MAP, W_ENTRY, W_COPY, W_KIND1, W_KIND2, W_PIC, W_NOT, W_THIN, NW };
static short WG[2][NW] = {{2, 1, 1, 0, 3, 1, 1, 1, 2, 4, 1, 0, 1}, {2, 1, 1, 0, 3, 1, 1, 1, 2, 4, 1, 0, 1}}, *WS = WG[0]; /* same-size puzzles, others */

static Op *add2(const char *name, int kind, int on, int cost, int k, FnII f, FnLI g) {
  Op *o = &ops[nops++];
  memset(o, 0, sizeof *o);
  strncpy(o->name, name, sizeof o->name - 1);
  o->kind = kind; o->on = on; o->cost = cost; o->k = k; o->f = f; o->g = g;
  return o;
}
enum { TERM = 1, NUM = 2, GROW = 4, BC = 8 };
static void addn(const char *base, const char *const *arg, int n, int kind, int on, int flags, int cost, FnII f, FnLI g) {
  char b[80];
  for (int k = 0; k < n; k++) if (arg[k][0]) {
    snprintf(b, sizeof b, "%s%s%s", base, base[0] ? " " : "", arg[k]);
    Op *o = add2(b, kind, on, cost, k, f, g);
    o->term = !!(flags & TERM); o->num = !!(flags & NUM); o->grow = !!(flags & GROW); o->bc = !!(flags & BC);
  }
}
#define N_(a) (int)(sizeof(a) / sizeof(a[0]))
#define LIST(...) (const char *const[]){__VA_ARGS__}, N_(((const char *const[]){__VA_ARGS__}))

static int o_measure(const Img *a, Img *o, int k, int e) { /* one number about the whole picture */
  static const int PR[] = {P_COLS, P_SYMH, P_SYMV, P_CELLS, P_HOLES, P_H, P_W, P_SQUARE};
  int v;
  if (k < 8) v = prop(a, 1, 0, PR[k], e);
  else if (k == 11) { int c[10]; hist(a, c); v = 0; for (int x = 1; x < 10; x++) if (c[x] > v) v = c[x]; }
  else { label(a, k == 8 ? 4 : 8, k == 10); v = nlab; }
  if (!mk(o, 1, 1, a->x, a->y)) return 0;
  o->p[0] = cap9(v + (k == 1 || k == 2 || k == 4 || k == 7));
  return 1;
}

static void init_ops(void) {
  if (nops) return;
  char b[80];
  add2("crop", II, 3, 7, 0, o_crop, 0);
  for (int c = 1; c < 10; c++) { snprintf(b, sizeof b, "keep %d", c); add2(b, II, 1, 9, c, o_keep, 0)->col = c; }
  for (int c = 1; c < 10; c++) { snprintf(b, sizeof b, "drop %d", c); add2(b, II, 1, 9, c, o_drop, 0)->col = c; }
  addn("", LIST("keep main", "drop main", "keep rarest", "drop rarest", "main as background", "negative", "rank colours", "swap colours", "one colour", "one colour, rarest"), II, 3, 0, 9, o_rel, 0);
  addn("", LIST("", "mirror", "flip", "half turn", "transpose", "antitranspose", "turn right", "turn left"), II, 3, 0, 11, o_rigid, 0);
  addn("", LIST("left half", "right half", "top half", "bottom half"), II, 3, 0, 10, o_half, 0);
  addn("", LIST("fill holes", "fill holes (corners leak)", "holes", "holes (corners leak)"), II, 3, 0, 9, o_fill, 0);
  addn("", LIST("outline", "outline 8", "inside", "inside 8"), II, 3, 0, 10, o_hollow, 0);
  addn("", LIST("halo", "halo 8", "corners"), II, 3, 0, 10, o_ring, 0);
#define RAYN LIST("up", "down", "left", "right", "sideways", "up and down", "plus", "up-left", "up-right", "down-left", "down-right", "diagonal \\", "diagonal /", "cross")
  addn("shoot", RAYN, II, 1, 0, 10, o_ray, 0);
  int from = nops;
  addn("shoot through", RAYN, II, 1, 0, 11, o_ray, 0);
  for (int i = from; i < nops; i++) ops[i].k += 14;
  addn("link", LIST("sideways", "up and down", "both ways", "diagonally"), II, 3, 0, 9, o_link, 0);
  addn("fall", LIST("up", "down", "left", "right"), II, 1, 0, 10, o_fall, 0);
  addn("tumble", LIST("up", "down", "left", "right"), II, 1, 0, 10, o_tumble, 0);
  addn("", LIST("drop blank lines", "drop repeated lines", "drop solid lines", "keep solid lines"), II, 1, 0, 10, o_squeeze, 0);
  ops[nops - 1].f = o_onlylines;
  add2("shrink", II, 1, 9, 0, o_scale, 0);
  add2("one tile", II, 1, 9, 0, o_untile, 0);
  addn("enlarge", LIST("", "", "2", "3", "4", "5"), II, 1, GROW, 11, o_scale, 0);
  addn("enlarge by", LIST("colours", "cells"), II, 1, GROW, 11, o_byco, 0);
  addn("tile", LIST("1x2", "2x1", "2x2", "1x3", "3x1", "3x3"), II, 1, GROW, 11, o_tile, 0);
  addn("mirror", LIST("right", "below", "both", "left", "above"), II, 1, GROW, 10, o_mirror, 0);
  add2("pinwheel", II, 1, 11, 5, o_mirror, 0)->grow = 1;
  addn("", LIST("solid main", "solid rarest", "", "", "rows in main colour", "columns in main colour"), II, 3, 0, 10, o_solid, 0);
  addn("cell of", LIST("", "", "main", "rarest"), II, 3, BC, 8, o_solid, 0);
  addn("", LIST("spread", "spread 8"), II, 1, 0, 11, o_spread, 0);
  addn("spread", LIST("sideways", "up and down"), II, 1, 0, 10, o_reach, 0);
  addn("complete", LIST("mirror", "flip", "both", "transpose", "antitranspose", "all", "symmetry"), II, 3, 0, 10, o_sym, 0);
  ops[nops - 2].cost = 9; ops[nops - 1].cost = 8;
  addn("complete", LIST("pattern", "rows pattern", "columns pattern"), II, 1, 0, 9, o_period, 0);
  addn("complete", LIST("diagonals /", "diagonals \\"), II, 1, 0, 9, o_diag, 0);
  addn("", LIST("remove specks", "remove specks 4", "remove small specks", "smooth specks"), II, 1, 0, 10, o_denoise, 0);
  addn("", LIST("trim", "add margin", "edge only"), II, 3, 0, 10, o_edge, 0);
  addn("self at", LIST("filled", "blank", "main", "rarest"), II, 1, GROW, 11, o_self, 0);
  addn("roll", LIST("up", "down", "left", "right"), II, 1, 0, 12, o_roll, 0);
  addn("step", LIST("up its height", "down its height", "left its width", "right its width", "up", "down", "left", "right"), II, 2, 0, 11, o_step, 0);
  add2("fill box", II, 3, 8, 0, o_box, 0);
  addn("", LIST("centre", "top-left cell", "top-right cell", "bottom-left cell", "bottom-right cell", "corner cells"), II, 2, 0, 10, o_spot, 0);
  addn("", LIST("largest blank box", "", "blank 2x2", "blank 3x3", "blank 4x4"), II, 1, 0, 11, o_blank, 0);
  add2("unfold around rarest", II, 1, 11, 0, o_unfold, 0);
  for (int c = 1; c < 10; c++) { snprintf(b, sizeof b, "unfold around %d", c); add2(b, II, 1, 11, c, o_unfold, 0)->col = c; }
  add2("unfold around main", II, 1, 12, 10, o_unfold, 0);
  add2("pull to main", II, 1, 12, 0, o_pull, 0);
  for (int c = 1; c < 10; c++) { snprintf(b, sizeof b, "pull to %d", c); add2(b, II, 1, 11, c, o_pull, 0)->col = c; }
  addn("beam", LIST("straight", "diagonal"), II, 1, 0, 10, o_beam, 0);
  addn("layers", LIST("reversed", "moved in", "moved out"), II, 1, 0, 11, o_rings, 0);
  addn("wallpaper", LIST("everywhere", "down", "across"), II, 1, 0, 10, o_wall, 0);
  addn("", LIST("what changed", "the rest", "input under it", "input in its box"), II, 1, 0, 8, o_root, 0);
  addn("carry on", LIST("down", "right", "up", "left", "down, spaced", "right, spaced", "up, spaced", "left, spaced"), II, 1, 0, 10, o_cont, 0);
  addn("corner ray", LIST("up-left", "up-right", "down-left", "down-right", "\\", "/", "all"), II, 1, 0, 11, o_horn, 0);
  add2("hits on main", II, 1, 11, 0, o_hit, 0);
  for (int c = 1; c < 10; c++) { snprintf(b, sizeof b, "hits on %d", c); add2(b, II, 1, 11, c, o_hit, 0)->col = c; }
  addn("sort rows", LIST("up", "down"), II, 1, 0, 11, o_linesort, 0);
  addn("sort columns", LIST("", "", "up", "down"), II, 1, 0, 11, o_linesort, 0);
  addn("cut through", LIST("up and down", "sideways", "both ways"), II, 1, 0, 11, o_bleed, 0);
  addn("", LIST("flood", "flood 8"), II, 1, 0, 10, o_flood, 0);
  add2("stretch to fit", II, 1, 10, 0, o_stretch, 0);
  addn("move to the middle", LIST("sideways", "up and down", "both ways"), II, 1, 0, 11, o_middle, 0);
  addn("centre on main", LIST("", "", "", "sideways", "up and down", "both ways"), II, 1, 0, 11, o_middle, 0);
  addn("recolour by key", LIST("left to right", "right to left"), II, 1, 0, 11, o_legend, 0);
  addn("bounce", LIST("up, left", "up, right", "down, left", "down, right", "left, up", "left, down", "right, up", "right, down"), II, 1, 0, 11, o_bounce, 0);
  opwin = nops;
  addn("window", LIST("top-left", "top-right", "bottom-left", "bottom-right", "padded", "stretched", "row by row", "column by column", "every other cell"), II, 1, GROW, 9, o_window, 0);

  /* facts about a cell or a picture: features only, never expanded */
  addn("", LIST("row parity", "column parity", "checkerboard", "row mod 3", "column mod 3", "diagonal mod 3", "ring parity", "ring", "main diagonal", "other diagonal", "row", "column", "row from bottom", "column from right", "row parity from bottom", "column parity from right"), II, 1, TERM | NUM, 11, o_place, 0);
  addn("neighbour", LIST("up", "down", "left", "right", "up-left", "up-right", "down-left", "down-right"), II, 1, TERM, 10, o_next, 0);
  addn("first seen", LIST("up", "down", "left", "right", "up-left", "up-right", "down-left", "down-right"), II, 1, TERM, 11, o_look, 0);
  addn("", LIST("filled neighbours 4", "filled neighbours 8", "filled corners", "equal neighbours", "filled in row", "filled in column", "fullest row", "fullest column", "full row", "full column", "row and column filled"), II, 1, TERM | NUM, 11, o_near, 0);
  for (int c = 1; c < 10; c++) { snprintf(b, sizeof b, "beside %d", c); Op *o = add2(b, II, 1, 8, c, o_beside, 0); o->col = c; o->term = 1; }
  for (int c = 1; c < 10; c++) { snprintf(b, sizeof b, "diagonal to %d", c); Op *o = add2(b, II, 1, 9, c + 10, o_beside, 0); o->col = c; o->term = 1; }
  addn("tip", LIST("up-left", "up-right", "down-left", "down-right", "any"), II, 1, TERM, 10, o_tip, 0);
  addn("steps to", LIST("filled", "filled, parity", "", "", "rarest", "rarest, parity"), II, 1, TERM | NUM, 11, o_dist, 0);
  addn("king steps to", LIST("", "", "filled", "filled, parity", "", "", "rarest", "rarest, parity"), II, 1, TERM | NUM, 11, o_dist, 0);
  add2("only colour in sight", II, 1, 10, 0, o_sees, 0)->term = 1;
  addn("", LIST("", "blocked sides"), II, 1, TERM | NUM, 11, o_sees, 0);
  addn("number of", LIST("colours", "", "", "cells", "holes", "rows", "columns", "", "objects", "objects 8", "mixed objects", "main cells"), II, 1, TERM | NUM | BC, 11, o_measure, 0);
  addn("is", LIST("", "mirrored", "flipped", "", "", "", "", "square"), II, 1, TERM | NUM | BC, 11, o_measure, 0);

  addn("", LIST("objects", "objects 8", "", "mixed objects", "", "", "", "mixed boxes"), IL, 1, 0, 7, s_objects, 0);
  addn("", LIST("split colours", "split colours, crop"), IL, 1, 0, 9, s_colours, 0);
  addn("cut into", LIST("rows", "columns"), IL, 1, 0, 10, s_lines, 0);
  addn("", LIST("cut at solid lines", "cut at blank lines"), IL, 1, 0, 7, s_cells, 0);
  addn("cut", LIST("2 across", "3 across", "2 down", "3 down", "in squares"), IL, 1, 0, 9, s_equal, 0);
  addn("", LIST("frames", "inside frames"), IL, 1, 0, 9, s_frames, 0);
  addn("", LIST("corner-marked boxes", "inside corner marks"), IL, 1, 0, 9, s_marked, 0);

  static const int pk[] = {P_CELLS, P_BOX, P_H, P_W, P_COLS, P_HOLES, P_GAPS, P_TOP, P_LEFT, P_SYMH, P_SYMV, P_ODD, P_SAMESHAPE, P_SAMECOL, P_LONG, P_SQUARE};
  for (int i = 0; i < N_(pk); i++) for (int lo = 0; lo < 2; lo++) { snprintf(b, sizeof b, "pick %s %s", lo ? "least" : "most", PNAME[pk[i]]); add2(b, LI, 2, 9, pk[i] * 2 + lo, 0, p_pick); }
  for (int c = 1; c < 10; c++) for (int lo = 0; lo < 2; lo++) { snprintf(b, sizeof b, "pick %s of %d", lo ? "least" : "most", c); add2(b, LI, 2, 10, (P_HAS + c) * 2 + lo, 0, p_pick)->col = c; }
  addn("pick", LIST("odd shape", "odd colour", "odd size", "odd holes", "commonest"), LI, 2, 0, 9, 0, p_lone);
  addn("take", LIST("first", "second", "third", "fourth"), LI, 2, 0, 11, 0, p_nth);
  add2("take last", LI, 2, 11, -1, 0, p_nth);
  add2("take middle", LI, 2, 11, 9, 0, p_nth);
  addn("", LIST("put back", "join sideways", "join down", "join diagonally", "overlay", "overlay, first on top", "stamp overlay everywhere", "stamp first everywhere", "overlay, centred", "put back, small on top"), LI, 2, 0, 7, 0, p_join);
  ops[nops - 10].cost = 3;
  addn("paint", LIST("cells", "height", "width", "colours", "holes", "touches edge", "mirror", "flip", "solid", "same shape", "length", "same colour", "size rank", "size rank up", "left rank", "top rank", "height rank", "width rank", "hole rank", "odd cells", "tall", "inside", "touching"), LI, 2, TERM | NUM, 9, 0, p_paint);
  addn("number", LIST("row parity in object", "column parity in object", "checkerboard in object", "ring in object", "row in object", "column in object", "row from object bottom", "column from object right", "height parity", "width parity", "cell count parity", "part", "part row", "part column", "cells in part", "colours in part", "fullest part", "emptiest part"), LI, 2, TERM | NUM, 10, 0, p_local);
  addn("one cell each", LIST("main colour", "cells", "colours", "rarest colour"), LI, 2, 0, 9, 0, p_matrix);
  addn("bars", LIST("down", "up", "across"), LI, 2, 0, 10, 0, p_hist);
  addn("product", LIST("first by second", "second by first", "second at first", "first at second"), LI, 2, 0, 9, 0, p_prod);
  addn("count", LIST("down", "across", "diagonally"), LI, 2, 0, 10, 0, p_count);

  static const int fp[] = {P_CELLS, P_H, P_W, P_COLS, P_HOLES, P_EDGE, P_SYMH, P_SOLID, P_SAMESHAPE, P_SAMECOL, P_ODD, P_LONG, P_SQUARE, P_TALL, P_INSIDE, P_TOUCH};
  static const char *fm[] = {"keep most", "keep least", "drop most", "drop least", "keep unique", "keep shared"};
  for (int i = 0; i < N_(fp); i++) for (int m = 0; m < 6; m++) { snprintf(b, sizeof b, "%s %s", fm[m], PNAME[fp[i]]); add2(b, LL, 2, 11, fp[i] * 6 + m, 0, l_filter); }
  static const int so[] = {P_CELLS, P_TOP, P_LEFT, P_H, P_W, P_COLOUR};
  for (int i = 0; i < N_(so); i++) for (int d = 0; d < 2; d++) { snprintf(b, sizeof b, "sort by %s%s", PNAME[so[i]], d ? " down" : ""); add2(b, LL, 2, 11, so[i] * 2 + d, 0, l_sort); }
  addn("", LIST("without the first", "without the last", "reversed"), LL, 2, 0, 11, 0, l_order);
}
static void set_window(int h, int w) {
  static const char *c[9] = {"top-left", "top-right", "bottom-left", "bottom-right", "padded", "stretched", "row by row", "column by column", "every other cell"};
  CH = h; CW = w;
  for (int k = 0; k < 9; k++) snprintf(ops[opwin + k].name, sizeof ops[0].name, "window %dx%d %s", h, w, c[k]);
}

/* ---- enumeration --------------------------------------------------------- */

static State *st;
static int nst, *htab, *nxt, *stamp, stampid, bhead[MAXCOST + 1], btail[MAXCOST + 1];
static int twin; /* the state that push() found to hold the same pictures */
static u8 *done; /* every operation has been tried on this state */
static u64 *sthash;
static int NT, NQ, NE, SAME, CSAME; /* CSAME: every example keeps its size (SAME: those in view do) */
static Img OUT[MAXE];

static u64 mix(u64 h, u64 v) { h = (h ^ v) * 0x9E3779B97F4A7C15ULL; return h ^ (h >> 29); }
static u64 himg(u64 h, const Img *a) {
  int n = a->h * a->w, i = 0;
  h = mix(h, (u64)a->h | (u64)a->w << 8 | (u64)(a->x + 64) << 16 | (u64)(a->y + 64) << 32);
  for (; i + 8 <= n; i += 8) { u64 v; memcpy(&v, a->p + i, 8); h = mix(h, v); }
  u64 v = n;
  for (; i < n; i++) v = v << 8 | a->p[i];
  return mix(h, v);
}
static int apply(const State *s, int oi, State *t) {
  const Op *o = &ops[oi];
  int filled = 0;
  for (int e = 0; e < NE; e++) {
    const Img *in = s->im[e];
    int n = s->n[e], m = 0;
    Img *r = al(sizeof(Img) * (o->kind == IL ? MAXL : o->kind == LI ? 1 : n));
    if (!r) return 0;
    if (o->kind == II) {
      for (int i = 0; i < n; i++) { if (o->f(&in[i], &r[m], o->k, e)) m++; else if (!s->list) return 0; }
    } else if (o->kind == IL) m = o->f(in, r, o->k, e);
    else m = o->g(in, n, r, o->k, e);
    if (m <= 0 || oom) return 0;
    t->im[e] = r;
    t->n[e] = m;
    for (int i = 0; i < m; i++) { int z = r[i].h * r[i].w; const u8 *v = r[i].p; for (int q = 0; q < z; q++) filled |= 1 << v[q]; }
  }
  filled >>= 1;
  t->mask = filled;
  t->list = o->kind == IL || o->kind == LL || (o->kind == II && s->list);
  t->term = o->term && !t->list;
  return filled != 0;
}
static int push(State *t) { /* -1 if the same pictures were already reached */
  u64 h = t->list ? 77 : 11;
  for (int e = 0; e < NE; e++) { h = mix(h, t->n[e]); for (int i = 0; i < t->n[e]; i++) h = himg(h, &t->im[e][i]); }
  int m = (1 << HBITS) - 1, k = (int)(h & m);
  twin = -1;
  while (htab[k]) { if (sthash[htab[k] - 1] == h) { twin = htab[k] - 1; return -1; } k = (k + 1) & m; }
  if (nst >= MAXST) return -1;
  htab[k] = nst + 1;
  sthash[nst] = h;
  st[nst] = *t;
  nxt[nst] = -1;
  done[nst] = 0;
  if (t->cost <= MAXCOST) { if (bhead[t->cost] < 0) bhead[t->cost] = nst; else nxt[btail[t->cost]] = nst; btail[t->cost] = nst; }
  return nst++;
}
static int useless(const State *s, const Op *o, int full) { /* would only repeat a picture that is already there, or give a blank one */
  const Op *last = s->op >= 0 ? &ops[s->op] : 0;
  if (o->col && !(s->mask >> (o->col - 1) & 1)) return 1;
  if (!(s->mask & (s->mask - 1))) { /* one colour only */
    if (o->f == o_rel && (o->k < 4 || o->k >= 7)) return 1;
    if (o->f == o_solid && (o->k & 1)) return 1;
    if (o->g == 0 && o->kind == IL && (FnII)o->f == s_colours) return 1;
  }
  if (!last) return 0;
  if (full && o->f == o_place) return 1;
  if (o->f == o_rigid && last->f == o_rigid) return 1;
  if (o == last && (o->f == o_crop || o->f == o_fill || o->f == o_link || o->f == o_sym || o->f == o_period || o->f == o_fall || o->f == o_tumble || o->f == o_box || o->f == o_solid || o->f == o_linesort || o->f == o_wall || o->f == o_diag || o->f == o_reach || o->f == o_flood || o->f == o_ray)) return 1;
  return 0;
}
/* try every operation on one state; report() sees each result, new or known */
static int spread(int s, long budget, size_t room, void (*report)(int state, int isnew)) {
  int need = st[s].list ? 2 : 1, small = !st[s].list, full = !st[s].list;
  for (int e = 0; e < NE && small; e++) if (st[s].im[e]->h * 2 > CAN[e].h || st[s].im[e]->w * 2 > CAN[e].w) small = 0;
  for (int e = 0; e < NE && full; e++) if (st[s].im[e]->h != CAN[e].h || st[s].im[e]->w != CAN[e].w) full = 0;
  for (int o = 0; o < nops; o++) {
    if (!(ops[o].on & need) || (CSAME && ops[o].grow && !small)) continue;
    if (ops[o].kind != II && (ops[o].kind == LI || ops[o].kind == LL) != st[s].list) continue;
    if (useless(&st[s], &ops[o], full)) continue;
    if (work > budget || apos > room || nst >= MAXST) return 0;
    size_t keep = apos;
    State t;
    t.cost = st[s].cost + ops[o].cost + (ops[o].col ? 3 : 0); t.op = o; t.par = s;
    work += 60;
    if (!apply(&st[s], o, &t)) { apos = keep; continue; }
    int k = push(&t);
    if (k < 0) apos = keep;
    if (report && (k >= 0 || twin >= 0)) report(k >= 0 ? k : twin, k >= 0);
  }
  done[s] = 1;
  return 1;
}
static void enumerate(long budget) { /* cheapest pictures first */
  State r;
  memset(&r, 0, sizeof r);
  for (int e = 0; e < NE; e++) { r.im[e] = &CAN[e]; r.n[e] = 1; }
  r.op = -1; r.par = -1; r.cost = 0; r.mask = 511;
  push(&r);
  size_t room = acap - acap / 4; /* leave a quarter of the memory for the rules */
  for (int c = 0; c <= MAXCOST; c++) for (int s = bhead[c]; s >= 0; s = nxt[s]) if (!st[s].term && !spread(s, budget, room, 0)) return;
}

/* A second pass, for puzzles the first one cannot explain: go on from the
 * pictures that already say most about the answer, however long their path. */
static double nlog[MAXE * MAXS * MAXS + 1];
static double promise(const State *s) { /* share of the uncertainty about the output cells that this picture removes, once the input cell is known; less a price for its colours */
  static int n[10][10][10];
  int cells = 0, fits = 1;
  for (int e = 0; e < NT; e++) if (s->im[e]->h != OUT[e].h || s->im[e]->w != OUT[e].w) fits = 0;
  if (!fits && !CSAME) { /* does it hold the output as a part? */
    for (int e = 0; e < NT; e++) {
      const Img *a = s->im[e], *b = &OUT[e];
      int found = 0;
      if (a->h < b->h || a->w < b->w) return 0;
      for (int i = 0; i + b->h <= a->h && !found; i++) for (int j = 0; j + b->w <= a->w && !found; j++) {
        int ok = 1;
        for (int r = 0; r < b->h && ok; r++) ok = !memcmp(&AT(a, i + r, j), b->p + r * b->w, b->w);
        found = ok;
      }
      work += a->h * a->w / 4;
      if (!found) return 0;
    }
    return 0.8;
  }
  memset(n, 0, sizeof n);
  for (int e = 0; e < NT; e++) {
    const Img *a = s->im[e], *b = &OUT[e];
    for (int i = 0; i < b->h; i++) for (int j = 0; j < b->w; j++) {
      int x = fits ? AT(a, i, j) : INB(a, i - a->x, j - a->y) ? AT(a, i - a->x, j - a->y) : 0;
      n[CSAME ? AT(&CAN[e], i, j) : 0][x][AT(b, i, j)]++;
      cells++;
    }
  }
  work += cells + 200;
  double hz = 0, hx = 0;
  int cz = 0, cx = 0;
  for (int z = 0; z < (CSAME ? 10 : 1); z++) {
    int tz = 0, ty[10] = {0};
    for (int x = 0; x < 10; x++) {
      int t = 0;
      for (int y = 0; y < 10; y++) { int k = n[z][x][y]; if (k) { t += k; ty[y] += k; hx -= nlog[k]; } }
      if (t) { hx += nlog[t]; cx++; tz += t; }
    }
    if (tz) { hz += nlog[tz]; cz++; for (int y = 0; y < 10; y++) hz -= nlog[ty[y]]; }
  }
  if (hz < 1e-9) return 0;
  return (hz - hx - 0.5 * log2(cells) * (cx - cz)) / hz;
}
typedef struct { float v; int s; } Lead;
static Lead *lead;
static int nlead, *kids, nkids;
static long guide_budget; static size_t guide_room;
static void lead_push(float v, int s) {
  if (nlead >= MAXST) return;
  int i = nlead++;
  while (i && lead[(i - 1) / 2].v < v) { lead[i] = lead[(i - 1) / 2]; i = (i - 1) / 2; }
  lead[i].v = v; lead[i].s = s;
}
static Lead lead_pop(void) {
  Lead top = lead[0], x = lead[--nlead];
  int i = 0;
  for (;;) { int c = 2 * i + 1; if (c >= nlead) break; if (c + 1 < nlead && lead[c + 1].v > lead[c].v) c++; if (lead[c].v <= x.v) break; lead[i] = lead[c]; i = c; }
  if (nlead) lead[i] = x;
  return top;
}
static void consider(int s, int isnew) {
  if (st[s].list) { if (!done[s] && nkids < MAXL * 8) kids[nkids++] = s; return; }
  if (!isnew || st[s].term) return;
  double v = promise(&st[s]);
  if (v > 0.02) lead_push(v - 0.003 * st[s].cost, s);
}
static void guided(long budget) {
  guide_budget = work + budget; guide_room = acap - acap / 5;
  nlead = 0;
  if (!nlog[2]) for (int i = 2; i < (int)(sizeof nlog / sizeof *nlog); i++) nlog[i] = i * log2(i);
  for (int s = 0; s < nst; s++) if (!st[s].list && !st[s].term) { if (work > guide_budget / 2 + (guide_budget - budget) / 2) break; double v = promise(&st[s]); if (v > 0.02) lead_push(v - 0.003 * st[s].cost, s); }
  float last = -9; int same = 0;
  while (nlead) {
    Lead b = lead_pop();
    if (b.v == last) { if (++same >= 3) continue; } else { last = b.v; same = 0; } /* equal scores are mostly the same picture in other words */
    nkids = 0;
    if (!done[b.s]) { if (!spread(b.s, guide_budget, guide_room, consider)) return; }
    else for (int k = b.s + 1; k < nst && nkids < MAXL; k++) if (st[k].par == b.s && st[k].list && !done[k]) kids[nkids++] = k;
    for (int k = 0, m = nkids; k < m; k++) { if (!spread(kids[k], guide_budget, guide_room, consider)) return; }
  }
}

/* ---- features ------------------------------------------------------------ */

enum { MEGA = SCALE > 1 ? 2400 : 512 };
enum { MAXPIC = 24000 * SCALE, MAXF = 12000 * SCALE, MAXP = 16000 * SCALE, MAXW = MAXE * MAXS * MAXS / 64 + 1, FB = SCALE > 4 ? 20 : SCALE > 1 ? 19 : 17 };
/* kind 0: a grid per example; 1: a fixed colour; 2: one value per example */
typedef struct { int st, cost, tcost; u8 kind, num, val[MAXE], h[MAXE], w[MAXE]; u8 *v[MAXE]; } Pic;
typedef struct { int pic, cost, tcost, neq; u8 *t; u64 *eq; } Feat; /* tcost: its cost inside a test */
typedef struct { int f, c, cost; u64 *b; } Pred;
static Pic *PC;
static Feat *F;
static Pred *P;
static int npic, nf, np, W, NTR, nview, view[MAXE], nask, ask[MAXE];
static u8 *Y;
static u64 ALL[MAXW], HARD[MAXW], EX[MAXE][MAXW]; /* training cells; those that change; those of each example */
static u8 *exid;

static int cmppic(const void *a, const void *b) { const Pic *x = a, *y = b; return x->cost != y->cost ? x->cost - y->cost : x->st - y->st; }
static void pictures(void) { /* those that could be part of an output, judged by the examples in view only */
  static u64 seen[1 << FB];
  static u8 tmp[MAXS * MAXS];
  memset(seen, 0, sizeof seen);
  npic = 0;
  int one = 1;
  SAME = 1;
  for (int u = 0; u < nview; u++) { const Img *a = &CAN[view[u]], *b = &OUT[view[u]]; if (b->h * b->w != 1) one = 0; if (a->h != b->h || a->w != b->w) SAME = 0; }
  for (int c = 0; c < 10; c++) {
    int in = 0;
    for (int u = 0; u < nview; u++) { const Img *b = &OUT[view[u]]; for (int q = 0; q < b->h * b->w; q++) in |= b->p[q] == c; }
    if (!in) continue;
    Pic *f = &PC[npic++];
    memset(f, 0, sizeof *f);
    f->st = -1; f->kind = 1; f->cost = f->tcost = WS[W_PIC] + WS[W_FIXED] + (c ? WS[W_COLOUR] : 0);
    memset(f->val, c, MAXE);
  }
  for (int c = 0; c <= MAXCOST; c++) for (int s = bhead[c]; s >= 0 && npic < MAXPIC; s = nxt[s]) {
    if (st[s].list) continue;
    const Op *o = st[s].op >= 0 ? &ops[st[s].op] : 0;
    Pic f;
    memset(&f, 0, sizeof f);
    f.st = s; f.num = o && o->num;
    int cell = !one, fit = 1;
    for (int e = 0; e < NE; e++) if (st[s].im[e]->h * st[s].im[e]->w != 1) cell = 0;
    if (cell && (!SAME || (o && o->bc))) f.kind = 2;
    if (!f.kind && !SAME) for (int u = 0; u < nview && fit; u++) { const Img *a = st[s].im[view[u]], *b = &OUT[view[u]]; if (a->h != b->h || a->w != b->w) fit = 0; }
    if (!fit) continue;
    u64 h = 5 + f.kind;
    size_t keep = apos;
    for (int e = 0; e < NE; e++) {
      const Img *a = st[s].im[e];
      if (f.kind) { f.val[e] = a->p[0]; h = mix(h, a->p[0]); continue; }
      const u8 *v = a->p;
      f.h[e] = a->h; f.w[e] = a->w;
      if (SAME && (a->h != CAN[e].h || a->w != CAN[e].w)) { /* paste it where it came from */
        const Img *k = &CAN[e];
        f.h[e] = k->h; f.w[e] = k->w;
        memset(tmp, 0, (size_t)k->h * k->w);
        for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (INB(k, a->x + i, a->y + j)) tmp[(a->x + i) * k->w + a->y + j] = AT(a, i, j);
        u8 *t = al((size_t)k->h * k->w);
        if (!t) { apos = keep; return; }
        memcpy(t, tmp, (size_t)k->h * k->w);
        v = t;
      }
      f.v[e] = (u8 *)v;
      int n = f.h[e] * f.w[e], i = 0;
      h = mix(h, f.h[e] * 64 + f.w[e]);
      for (; i + 8 <= n; i += 8) { u64 x; memcpy(&x, v + i, 8); h = mix(h, x); }
      for (; i < n; i++) h = mix(h, v[i]);
      work += n / 4;
    }
    unsigned k = h >> (64 - FB);
    while (seen[k] && seen[k] != h) k = (k + 1) & ((1 << FB) - 1);
    if (seen[k]) { apos = keep; continue; }
    seen[k] = h;
    f.cost = f.tcost = WS[W_PIC];
    unsigned cols = 0;
    for (int q = s; q > 0; q = st[q].par) { const Op *p = &ops[st[q].op]; f.cost += p->w[!CSAME]; f.tcost += p->w[!CSAME] + p->t[!CSAME]; if (p->col) cols |= 1u << p->col; }
    f.cost += __builtin_popcount(cols) * WS[W_COLOUR]; f.tcost += __builtin_popcount(cols) * WS[W_COLOUR];
    PC[npic++] = f;
  }
  qsort(PC, npic, sizeof(Pic), cmppic);
}

/* look at the pictures through some of the examples (view) and answer others (ask) */
static int make_view(void) {
  SAME = 1; NTR = 0;
  for (int t = 0; t < nview; t++) { int e = view[t]; if (OUT[e].h != CAN[e].h || OUT[e].w != CAN[e].w) SAME = 0; NTR += OUT[e].h * OUT[e].w; }
  W = (NTR + 63) / 64;
  int *perm = al(sizeof(int) * NTR);
  u8 *y0 = al(NTR), *ex0 = al(NTR), *hard = al(NTR), *used = al(NTR), *flat = al(NTR);
  Y = al(NTR); exid = al(NTR);
  if (!exid) return 0;
  memset(used, 0, NTR);
  int t = 0, m = 0;
  for (int u = 0; u < nview; u++) { int e = view[u]; for (int q = 0; q < OUT[e].h * OUT[e].w; q++, t++) { ex0[t] = u; y0[t] = OUT[e].p[q]; hard[t] = SAME ? OUT[e].p[q] != CAN[e].p[q] : OUT[e].p[q] != 0; } }
  /* order the cells: a mixed sample first, then the cells that change, then the rest */
  unsigned rng = 12345;
  for (int pass = 0; pass < 2; pass++) for (int k = 0, got = 0; k < 400 && got < 32; k++) { rng = rng * 1103515245u + 12345u; int q = (rng >> 8) % NTR; if (!used[q] && hard[q] == (pass == 0)) { used[q] = 1; perm[m++] = q; got++; } }
  for (int want = 1; want >= 0; want--) for (int q = 0; q < NTR; q++) if (!used[q] && hard[q] == want) { used[q] = 1; perm[m++] = q; }
  memset(ALL, 0, sizeof ALL); memset(HARD, 0, sizeof HARD); memset(EX, 0, sizeof EX);
  for (int q = 0; q < NTR; q++) { Y[q] = y0[perm[q]]; exid[q] = ex0[perm[q]]; EX[exid[q]][q >> 6] |= 1ULL << (q & 63); ALL[q >> 6] |= 1ULL << (q & 63); if (hard[perm[q]]) HARD[q >> 6] |= 1ULL << (q & 63); }
  nf = 0;
  for (int k = 0; k < npic && nf < MAXF; k++) {
    Feat *f = &F[nf];
    int n = 0;
    for (int u = 0; u < nview; u++) { int e = view[u], s = OUT[e].h * OUT[e].w; if (PC[k].kind) memset(flat + n, PC[k].val[e], s); else memcpy(flat + n, PC[k].v[e], s); n += s; }
    f->t = al(NTR); f->eq = al(8 * W);
    if (!f->eq) { oom = 0; break; }
    memset(f->eq, 0, 8 * W);
    f->neq = 0;
    for (int q = 0; q < NTR; q++) { u8 x = flat[perm[q]]; f->t[q] = x; if (x == Y[q]) { f->eq[q >> 6] |= 1ULL << (q & 63); f->neq++; } }
    f->pic = k; f->cost = PC[k].cost; f->tcost = PC[k].tcost;
    nf++;
  }
  work += (long)nf * NTR / 8;
  return nf > 0;
}

/* ---- rules --------------------------------------------------------------- */

typedef struct { int f, c, neg, t; } Step; /* if feature f is filled (c < 0) or has value c: use feature t */
typedef struct { int kind, cost, n, last, thin; Step s[4]; u8 map[100]; } Prog; /* 0: steps then `last`; 1: colour map; 2: two-picture table */
typedef struct { u64 h; double w; int votes; unsigned broken; Prog best; u8 *cells; u8 th[MAXE], tw[MAXE]; } Ans; /* broken: common facts it does not keep */
#ifndef MARGIN
#define MARGIN 25 /* rules this much longer than the shortest no longer matter */
#endif
#ifndef GUIDE
#define GUIDE 100 /* percent of the budget for a second, guided pass */
#define WEAK 45   /* when the best rule is longer than this */
#endif
#ifndef LIMIT
#define LIMIT 90 /* longer rules than this were never right in practice */
#endif
enum { MAXA = 300, MAXV = 40000 };
static Ans *A;
static int na, nv, *vcost, *vans, bestcost;

/* what a rule is made of: every distinct operation once, every distinct colour once, plus its structure */
static short used[256]; static u8 usedt[256]; static int nused; /* the operations of the last rule measured, and whether only tests use them */
static int SX[NW];
static unsigned walk(int f, int test) {
  const Pic *p = &PC[F[f].pic];
  unsigned cols = 0;
  if (p->kind == 1) { SX[W_PIC]++; SX[W_FIXED]++; return p->val[0] ? 1u << p->val[0] : 0; }
  int s = p->st;
  if (stamp[s] != stampid) SX[W_PIC]++;
  while (s > 0 && stamp[s] != stampid) {
    stamp[s] = stampid;
    if (nused < 256) { used[nused] = st[s].op; usedt[nused++] = test; }
    if (ops[st[s].op].col) cols |= 1u << ops[st[s].op].col;
    s = st[s].par;
  }
  if (s == 0) stamp[0] = stampid;
  return cols;
}
static int rulecost(const Prog *p, int closed) {
  int c = 0;
  unsigned cols = 0;
  stampid++; nused = 0;
  memset(SX, 0, sizeof SX);
  if (p->kind == 0) {
    for (int i = 0; i < p->n; i++) cols |= walk(p->s[i].t, 0);
    if (closed) cols |= walk(p->last, 0);
    for (int i = 0; i < p->n; i++) {
      const Step *s = &p->s[i];
      cols |= walk(s->f, 1);
      SX[W_CASE]++; SX[W_NOT] += s->neg;
      if (s->c >= 0) { if (PC[F[s->f].pic].num) SX[W_NUM] += s->c < 3 ? s->c : 3; else { SX[W_IS]++; if (s->c) cols |= 1u << s->c; } }
    }
  } else {
    cols |= walk(p->s[0].f, p->kind == 2);
    if (p->kind == 2) cols |= walk(p->s[1].f, 1);
    SX[p->kind == 1 ? W_KIND1 : W_KIND2]++;
    for (int x = 0; x < 100; x++) if (p->map[x] < 10) {
      int y = p->map[x];
      if (y == x / 10 && !PC[F[p->s[0].f].pic].num) SX[W_COPY] += p->kind == 2;
      else if (p->kind == 2 && y == x % 10 && !PC[F[p->s[1].f].pic].num) SX[W_COPY]++;
      else { SX[p->kind == 1 ? W_MAP : W_ENTRY]++; if (y) cols |= 1u << y; }
    }
  }
  SX[W_COLOUR] = __builtin_popcount(cols >> 1);
  SX[W_THIN] = p->thin;
  for (int i = 0; i < nused; i++) { const Op *o = &ops[used[i]]; c += o->w[!CSAME] + (usedt[i] ? o->t[!CSAME] : 0); }
  for (int i = 0; i < NW; i++) c += SX[i] * WS[i];
  return c;
}

static int value(int f, int e, int z) { const Pic *p = &PC[F[f].pic]; return p->kind ? p->val[e] : p->v[e][z]; }
static int answer(const Prog *p, u8 *out, u8 *th, u8 *tw) { /* apply a rule to the examples in `ask` */
  int ids[9], k = 0, n = 0;
  if (p->kind == 0) { for (int i = 0; i < p->n; i++) { ids[k++] = p->s[i].f; ids[k++] = p->s[i].t; } ids[k++] = p->last; }
  else for (int i = 0; i < p->n; i++) ids[k++] = p->s[i].f;
  for (int q = 0; q < nask; q++) {
    int e = ask[q], h = 0, w = 0;
    for (int i = 0; i < k; i++) { const Pic *c = &PC[F[ids[i]].pic]; if (c->kind) continue; if (!h) { h = c->h[e]; w = c->w[e]; } else if (h != c->h[e] || w != c->w[e]) return 0; }
    if (!h) { if (!SAME) return 0; h = CAN[e].h; w = CAN[e].w; }
    th[q] = h; tw[q] = w;
    for (int z = 0; z < h * w; z++, n++) {
      if (p->kind == 0) {
        int t = p->last;
        for (int i = 0; i < p->n; i++) { int x = value(p->s[i].f, e, z), on = p->s[i].c < 0 ? x != 0 : x == p->s[i].c; if (on != p->s[i].neg) { t = p->s[i].t; break; } }
        out[n] = value(t, e, z);
      } else {
        out[n] = p->map[value(p->s[0].f, e, z) * 10 + (p->kind == 2 ? value(p->s[1].f, e, z) : 0)];
        if (out[n] > 9) return 0;
      }
    }
  }
  return n;
}
static int cap(void) { return bestcost + MARGIN < LIMIT ? bestcost + MARGIN : LIMIT; }
static void emit(Prog *p) {
  static u8 out[MAXE * MAXS * MAXS];
  u8 th[MAXE] = {0}, tw[MAXE] = {0};
  if (nv >= MAXV) return;
  p->cost = rulecost(p, 1);
  if (p->cost > cap()) return;
  int n = answer(p, out, th, tw), k;
  if (!n) return;
  u64 h = 3;
  for (int q = 0; q < nask; q++) h = mix(h, th[q] * 64 + tw[q]);
  for (int z = 0; z < n; z++) h = mix(h, out[z]);
  for (k = 0; k < na; k++) if (A[k].h == h) break;
  if (k == na) {
    if (na >= MAXA) return;
    A[na].cells = al(n);
    if (!A[na].cells) { oom = 0; return; }
    memcpy(A[na].cells, out, n);
    memcpy(A[na].th, th, MAXE); memcpy(A[na].tw, tw, MAXE);
    A[na].h = h; A[na].votes = 0; A[na].best = *p; A[na].w = 0;
    na++;
  }
  A[k].votes++;
  if (p->cost < A[k].best.cost) A[k].best = *p;
  if (p->cost < bestcost) bestcost = p->cost;
  vcost[nv] = p->cost; vans[nv++] = k;
}

static int pc64(u64 x) { return __builtin_popcountll(x); }
static int covers(const u64 *r, const u64 *eq) { for (int i = 0; i < W; i++) if (r[i] & ~eq[i]) return 0; return 1; }

/* Terms: the pictures worth using as an answer, cheapest first, at most a few
 * per pattern of right cells. right[] says, for every training cell, which terms
 * are right there, so "right on all of these cells" is an AND over a few rows. */
static int nterm, *termf, tw, *cord;
static u64 *right;
static void flip64(u64 *a) { /* transpose a 64 x 64 bit square */
  u64 m = 0x00000000FFFFFFFFULL;
  for (int j = 32; j; j >>= 1, m ^= m << j) for (int k = 0; k < 64; k = (k + j + 1) & ~j) { u64 t = ((a[k] >> j) ^ a[k + j]) & m; a[k] ^= t << j; a[k + j] ^= t; }
}
static int *ccount;
static int cmpcell(const void *a, const void *b) { int x = *(const int *)a, y = *(const int *)b; return ccount[x] != ccount[y] ? ccount[x] - ccount[y] : x - y; }
static void terms(void) {
  static u64 key[1 << FB];
  static u8 cnt[1 << FB];
  memset(key, 0, sizeof key);
  memset(cnt, 0, sizeof cnt);
  nterm = 0;
  termf = al(sizeof(int) * nf);
  if (!termf) { oom = 0; return; } /* no terms: cover() then finds nothing */
  for (int f = 0; f < nf; f++) {
    u64 h = 7;
    for (int i = 0; i < W; i++) h = mix(h, F[f].eq[i]);
    if (!h) h = 1;
    unsigned k = h >> (64 - FB);
    while (key[k] && key[k] != h) k = (k + 1) & ((1 << FB) - 1);
    key[k] = h;
    if (F[f].neq == 0 || cnt[k] >= 4) continue;
    cnt[k]++;
    termf[nterm++] = f;
  }
  tw = (nterm + 511) / 512 * 8;
  right = al(sizeof(u64) * tw * (size_t)W * 64);
  cord = al(sizeof(int) * NTR);
  ccount = al(sizeof(int) * NTR);
  if (!ccount) { oom = 0; nterm = 0; return; }
  for (int t = 0; t < tw * 64; t += 64) for (int i = 0; i < W; i++) {
    u64 sq[64];
    for (int k = 0; k < 64; k++) sq[k] = t + k < nterm ? F[termf[t + k]].eq[i] : 0;
    flip64(sq);
    for (int k = 0; k < 64; k++) right[(size_t)(i * 64 + k) * tw + t / 64] = sq[k];
  }
  for (int q = 0; q < NTR; q++) { cord[q] = q; ccount[q] = 0; for (int i = 0; i < tw; i++) ccount[q] += pc64(right[(size_t)q * tw + i]); }
  qsort(cord, NTR, sizeof(int), cmpcell);
}
static int cmppred(const void *a, const void *b) { const Pred *x = a, *y = b; return x->cost != y->cost ? x->cost - y->cost : x->f != y->f ? x->f - y->f : x->c - y->c; }

static void predicates(int maxp) {
  static u64 seen[1 << FB], key[1 << FB];
  static u8 cnt[1 << FB];
  memset(seen, 0, sizeof seen);
  memset(key, 0, sizeof key);
  memset(cnt, 0, sizeof cnt);
  np = 0;
  for (int f = 0; f < nf && np < maxp; f++) if (PC[F[f].pic].kind != 1) {
    const Pic *pc = &PC[F[f].pic];
    int has[10] = {0}, kinds = 0;
    for (int q = 0; q < NTR; q++) has[F[f].t[q]] = 1;
    for (int c = 1; c < 10; c++) kinds += has[c];
    for (int c = -1; c < 10 && np < maxp; c++) {
      if (c == 0 || (c > 0 && !has[c]) || (c > 0 && kinds < 2 && has[0]) || (c < 0 && !has[0])) continue;
      size_t keep = apos;
      u64 *b = al(8 * W), hs = 9;
      if (!b) { oom = 0; goto done; }
      memset(b, 0, 8 * W);
      for (int q = 0; q < NTR; q++) if (c < 0 ? F[f].t[q] != 0 : F[f].t[q] == c) b[q >> 6] |= 1ULL << (q & 63);
      int any = 0, all = 1;
      for (int i = 0; i < W; i++) { any |= b[i] != 0; all &= b[i] == ALL[i]; hs = mix(hs, b[i]); }
      if (!any || all) { apos = keep; continue; }
      if (!hs) hs = 1;
      unsigned kk = hs >> (64 - FB);
      while (key[kk] && key[kk] != hs) kk = (kk + 1) & ((1 << FB) - 1);
      key[kk] = hs;
      if (cnt[kk] >= 4) { apos = keep; continue; }
      for (int q = 0; q < nask; q++) { /* two tests that agree on the examples may still differ on the question */
        int e = ask[q], n = pc->kind ? 1 : pc->h[e] * pc->w[e];
        u64 acc = pc->kind;
        for (int z = 0; z < n; z++) { u8 x = pc->kind ? pc->val[e] : pc->v[e][z]; acc = acc << 1 | (c < 0 ? x != 0 : x == c); if ((z & 63) == 63) { hs = mix(hs, acc); acc = 0; } }
        hs = mix(hs, acc + n);
      }
      if (!hs) hs = 1;
      unsigned k = hs >> (64 - FB);
      while (seen[k] && seen[k] != hs) k = (k + 1) & ((1 << FB) - 1);
      if (seen[k]) { apos = keep; continue; }
      seen[k] = hs; cnt[kk]++;
      P[np].f = f; P[np].c = c; P[np].cost = F[f].tcost + (c < 0 ? 0 : pc->num ? WS[W_NUM] * (c < 3 ? c : 3) : WS[W_IS] + WS[W_COLOUR]); P[np].b = b; np++;
    }
  }
done:
  qsort(P, np, sizeof(Pred), cmppred);
}

typedef struct { u64 r[MAXW]; Prog p; double score; } Node;
static int thin(const u64 *r) { /* does only one of several examples show this case? */
  int n = 0;
  for (int u = 0; u < nview && n < 2; u++) { u64 x = 0; for (int i = 0; i < W && !x; i++) x = r[i] & EX[u][i]; n += x != 0; }
  return nview > 1 && n < 2;
}

/* the five cheapest pictures that are right on every cell of r (-1: no more) */
enum { CB = 15 };
static u64 ckey[1 << CB];
static int cval[1 << CB][5];
static const int *cover(const u64 *r) {
  static const int none[5] = {-1, -1, -1, -1, -1};
  if (!nterm) return none;
  u64 h = 11;
  int got = 0, n = 0;
  const u64 *row[24];
  for (int i = 0; i < W; i++) h = mix(h, r[i]);
  if (!h) h = 1; /* 0 marks an empty slot */
  unsigned k = h >> (64 - CB);
  if (ckey[k] == h) return cval[k];
  ckey[k] = h;
  for (int i = 0; i < NTR && n < 24; i++) { int q = cord[i]; if (r[q >> 6] >> (q & 63) & 1) row[n++] = right + (size_t)q * tw; } /* the pickiest cells first */
  for (int b = 0; b < tw && got < 5; b += 8) {
    u64 v[8], any = 1;
    for (int i = 0; i < 8; i++) v[i] = ~0ULL;
    for (int c = 0; c < n && any; c++) { any = 0; for (int i = 0; i < 8; i++) { v[i] &= row[c][b + i]; any |= v[i]; } }
    if (any) for (int i = 0; i < 8 && got < 5; i++) for (u64 x = v[i]; x && got < 5; x &= x - 1) { int t = (b + i) * 64 + __builtin_ctzll(x); if (t < nterm && covers(r, F[termf[t]].eq)) cval[k][got++] = termf[t]; }
  }
  work += tw / 2;
  while (got < 5) cval[k][got++] = -1;
  return cval[k];
}
/* the cheapest pictures that are right on every cell of r, given what the rule already uses */
static int leaf(const u64 *r, Prog *p, int slot, int own) {
  int best = -1, bc = 1 << 20;
  int *w = slot < 0 ? &p->last : 0;
#define TRY(cand) do { int id_ = (cand); if (w) *w = id_; else p->s[slot].t = id_; int c_ = rulecost(p, slot < 0); if (c_ < bc) { bc = c_; best = id_; } } while (0)
  if (own >= 0 && covers(r, F[own].eq)) TRY(own);
  for (int i = 0; i < p->n; i++) { if (i != slot && covers(r, F[p->s[i].t].eq)) TRY(p->s[i].t); if (covers(r, F[p->s[i].f].eq)) TRY(p->s[i].f); }
  const int *c = cover(r);
  for (int i = 0; i < 5 && c[i] >= 0; i++) TRY(c[i]);
  if (best < 0) return 0;
  if (w) *w = best; else p->s[slot].t = best;
  return 1;
}
static void expand(const Node *nd, Node *next, int *nn, int width, int plimit) {
  int hardall = 0, sofar = nd->p.n ? rulecost(&nd->p, 0) : 0;
  for (int i = 0; i < W; i++) hardall += pc64(HARD[i]);
  for (int q = 0; q < np && q < plimit && sofar + P[q].cost + WS[W_CASE] - 10 <= cap(); q++) for (int neg = 0; neg < 2; neg++) {
    u64 a[MAXW], b[MAXW], any = 0, rest = 0;
    for (int i = 0; i < W; i++) { u64 x = neg ? ~P[q].b[i] : P[q].b[i]; a[i] = nd->r[i] & x; b[i] = nd->r[i] & ~x; any |= a[i]; rest |= b[i]; }
    if (!any || !rest) break;
    Prog p = nd->p;
    int n = p.n;
    p.s[n].f = P[q].f; p.s[n].c = P[q].c; p.s[n].neg = neg; p.s[n].t = 0; p.n++;
    if (!leaf(a, &p, n, P[q].f)) continue;
    p.thin += thin(a);
    if (!neg || n) { Prog z = p; if (leaf(b, &z, -1, -1)) { z.thin += thin(b); emit(&z); } }
    if (!width) continue;
    int gain = 0, plain = 0;
    for (int i = 0; i < W; i++) { gain += pc64(a[i] & HARD[i]); plain += pc64(a[i]); }
    if (!gain) continue;
    double score = nd->score + 100.0 * gain / (hardall + 1) + 10.0 * plain / NTR - 0.6 * (rulecost(&p, 0) - sofar);
    int at = -1;
    for (int i = 0; i < *nn; i++) if (!memcmp(next[i].r, b, 8 * W)) { at = i; break; }
    if (at >= 0) { if (next[at].score >= score) continue; }
    else if (*nn < width) at = (*nn)++;
    else { at = 0; for (int i = 1; i < width; i++) if (next[i].score < next[at].score) at = i; if (next[at].score >= score) continue; }
    memcpy(next[at].r, b, 8 * W); next[at].p = p; next[at].score = score;
  }
}

static int thinmap(int i, int j) { /* table entries that only one of several examples shows */
  u64 m[100] = {0};
  int n = 0;
  for (int q = 0; q < NTR; q++) m[F[i].t[q] * 10 + (j < 0 ? 0 : F[j].t[q])] |= 1ULL << exid[q];
  for (int x = 0; x < 100; x++) n += m[x] && !(m[x] & (m[x] - 1));
  return nview > 1 ? n : 0;
}
static void rules(void) {
  static Node root, beam[3][16];
  Prog p;
  na = nv = 0; bestcost = 1 << 20;
  if (!nf) return;
  memset(&p, 0, sizeof p);
  for (int f = 0, got = 0; f < nf && got < 60; f++) if (F[f].neq == NTR && PC[F[f].pic].kind == 0) { p.kind = 0; p.n = 0; p.last = f; emit(&p); got++; }
  for (int f = 0; f < nf; f++) if (PC[F[f].pic].kind != 1 && F[f].neq < NTR) { /* the same picture in other colours */
    int m[10], ok = 1, first = -1, multi = 0;
    memset(m, -1, sizeof m);
    for (int q = 0; q < NTR && ok; q++) { int x = F[f].t[q]; if (m[x] < 0) m[x] = Y[q]; else if (m[x] != Y[q]) ok = 0; }
    if (!ok) continue;
    memset(p.map, 255, sizeof p.map);
    for (int x = 0; x < 10; x++) if (m[x] >= 0) { p.map[x * 10] = m[x]; if (first < 0) first = m[x]; else if (first != m[x]) multi = 1; }
    if (!multi) continue;
    p.kind = 1; p.n = 1; p.s[0].f = f; p.thin = thinmap(f, -1);
    emit(&p);
  }
  terms();
  memset(ckey, 0, sizeof ckey);
  predicates(MAXP);
  memset(&root, 0, sizeof root);
  memcpy(root.r, ALL, sizeof ALL);
  int n0 = 0, n1 = 0, n2 = 0;
  expand(&root, beam[0], &n0, 10, MAXP);
  if (bestcost > 30) for (int i = 0; i < n0; i++) expand(&beam[0][i], beam[1], &n1, 8, 6000 * SCALE);
  if (bestcost > 50) for (int i = 0; i < n1; i++) expand(&beam[1][i], beam[2], &n2, 5, 3000 * SCALE);
  if (bestcost > 70) for (int i = 0; i < n2; i++) { int z = 0; expand(&beam[2][i], 0, &z, 0, 1500 * SCALE); }
  int lim = nf < 2000 ? nf : 2000; /* a table over two pictures */
  if (bestcost > 22) for (int i = 0; i < lim; i++) if (PC[F[i].pic].kind != 1) for (int j = 0; j < i && F[i].cost + F[j].cost <= cap(); j++) if (PC[F[j].pic].kind != 1) {
    u8 m[100];
    int ok = 1, q = 0;
    const u8 *a = F[i].t, *b = F[j].t;
    memset(m, 255, 100);
    for (; q < NTR; q++) { u8 *s = &m[a[q] * 10 + b[q]]; if (*s == 255) *s = Y[q]; else if (*s != Y[q]) { ok = 0; break; } }
    work += q / 8 + 4;
    if (!ok) continue;
    memcpy(p.map, m, 100);
    p.kind = 2; p.n = 2; p.s[0].f = i; p.s[1].f = j; p.thin = thinmap(i, j);
    emit(&p);
  }
}
/* Facts that hold for every training pair. An answer that breaks one is less
 * likely, whatever rule it came from. */
static unsigned colours(const u8 *p, int n) { unsigned c = 0; for (int i = 0; i < n; i++) c |= 1u << p[i]; return c; }
static int parts(const u8 *p, int h, int w, int mixed) { /* number of objects: one colour side by side, or any colours touching */
  Img a = {0, 0, h, w, (u8 *)p};
  label(&a, mixed ? 8 : 4, mixed);
  return nlab;
}
static int looks(const u8 *p, int h, int w, int k) { /* unchanged by: 0 mirror, 1 flip, 2 half turn, 3 transpose */
  if (k == 3 && h != w) return 0;
  for (int i = 0; i < h; i++) for (int j = 0; j < w; j++) if (p[i * w + j] != (k == 0 ? p[i * w + w - 1 - j] : k == 1 ? p[(h - 1 - i) * w + j] : k == 2 ? p[(h - 1 - i) * w + w - 1 - j] : p[j * w + i])) return 0;
  return 1;
}
enum { F_KEPT, F_COUNT, F_MOVED, F_MIRROR, F_FLIP, F_HALF, F_DIAG, F_FULL, F_BLANK, F_ONLYBLANK, F_NOERASE, F_ONLYERASE, F_FROMIN, F_ALLIN, F_MANY, F_NCOL, F_PARTS, F_BLOBS, F_PAIRS, F_SEEN, NFACT };
typedef struct { u8 on[NFACT]; int ncol, parts, blobs; unsigned out, always; u64 pair[2]; } Facts;
static int pairbit(int x, int y) { return x * 10 + y; }
static void facts(const u8 *in, int ih, int iw, const u8 *out, int h, int w, Facts *f) { /* which facts hold for one pair */
  int same = ih == h && iw == w, ci[10], co[10];
  memset(f, 0, sizeof *f);
  Img a = {0, 0, ih, iw, (u8 *)in}, b = {0, 0, h, w, (u8 *)out};
  hist(&a, ci); hist(&b, co);
  unsigned x = colours(in, ih * iw), y = colours(out, h * w);
  f->on[F_KEPT] = same && !memcmp(ci, co, sizeof ci);
  f->on[F_COUNT] = same && ci[0] == co[0];
  f->on[F_MOVED] = !same || memcmp(in, out, (size_t)h * w);
  for (int k = 0; k < 4; k++) f->on[F_MIRROR + k] = looks(out, h, w, k);
  f->on[F_FULL] = !co[0]; f->on[F_BLANK] = co[0] > 0;
  f->on[F_ONLYBLANK] = f->on[F_NOERASE] = f->on[F_ONLYERASE] = same;
  if (same) for (int s = 0; s < h * w; s++) if (in[s] != out[s]) {
    if (in[s]) f->on[F_ONLYBLANK] = 0;
    if (!out[s]) f->on[F_NOERASE] = 0; else f->on[F_ONLYERASE] = 0;
    int p = pairbit(in[s], out[s]); f->pair[p >> 6] |= 1ULL << (p & 63);
  }
  f->on[F_FROMIN] = !(y & ~x); f->on[F_ALLIN] = !(x & ~y);
  f->on[F_MANY] = (y & (y - 1)) != 0;
  f->on[F_NCOL] = 1; f->ncol = __builtin_popcount(y);
  f->on[F_PARTS] = f->on[F_BLOBS] = 1; f->parts = parts(out, h, w, 0); f->blobs = parts(out, h, w, 1);
  f->on[F_PAIRS] = same; f->on[F_SEEN] = 1;
  f->out = y; f->always = y;
}
static Facts COMMON;
static void common(void) {
  Facts g;
  for (int u = 0; u < nview; u++) {
    int e = view[u];
    facts(CAN[e].p, CAN[e].h, CAN[e].w, OUT[e].p, OUT[e].h, OUT[e].w, &g);
    if (!u) { COMMON = g; continue; }
    for (int k = 0; k < NFACT; k++) COMMON.on[k] &= g.on[k];
    if (g.ncol != COMMON.ncol) COMMON.on[F_NCOL] = 0;
    if (g.parts != COMMON.parts) COMMON.on[F_PARTS] = 0;
    if (g.blobs != COMMON.blobs) COMMON.on[F_BLOBS] = 0;
    COMMON.out |= g.out; COMMON.always &= g.out;
    for (int i = 0; i < 2; i++) COMMON.pair[i] |= g.pair[i];
  }
  if (nview < 3) COMMON.on[F_PARTS] = 0;
  if (nview < 2) COMMON.on[F_BLOBS] = COMMON.on[F_PAIRS] = COMMON.on[F_NCOL] = 0;
  /* recolourings are only a fact when no example has one of its own */
  for (int u = 0; u < nview && COMMON.on[F_PAIRS]; u++) {
    u64 rest[2] = {0, 0};
    for (int v = 0; v < nview; v++) if (v != u) { int e = view[v]; facts(CAN[e].p, CAN[e].h, CAN[e].w, OUT[e].p, OUT[e].h, OUT[e].w, &g); rest[0] |= g.pair[0]; rest[1] |= g.pair[1]; }
    int e = view[u];
    facts(CAN[e].p, CAN[e].h, CAN[e].w, OUT[e].p, OUT[e].h, OUT[e].w, &g);
    if ((g.pair[0] & ~rest[0]) || (g.pair[1] & ~rest[1])) COMMON.on[F_PAIRS] = 0;
  }
}
static double doubt(Ans *a) { /* 1 if the answer keeps every common fact, less for each one it breaks */
  int broken[NFACT] = {0};
  const u8 *c = a->cells;
  for (int q = 0; q < nask; q++) {
    const Img *in = &CAN[ask[q]];
    Facts g;
    int h = a->th[q], w = a->tw[q];
    facts(in->p, in->h, in->w, c, h, w, &g);
    for (int k = 0; k < NFACT; k++) broken[k] |= COMMON.on[k] && !g.on[k];
    if (COMMON.on[F_NCOL] && g.ncol != COMMON.ncol) broken[F_NCOL] = 1;
    if (COMMON.on[F_PARTS] && g.parts != COMMON.parts) broken[F_PARTS] = 1;
    if (COMMON.on[F_BLOBS] && g.blobs != COMMON.blobs) broken[F_BLOBS] = 1;
    if (COMMON.on[F_PAIRS] && ((g.pair[0] & ~COMMON.pair[0]) || (g.pair[1] & ~COMMON.pair[1]))) broken[F_PAIRS] = 1;
    unsigned x = colours(in->p, in->h * in->w);
    if ((g.out & ~COMMON.out & ~x) || (COMMON.always & x & ~g.out)) broken[F_SEEN] = 1;
    c += h * w;
  }
  if (broken[F_KEPT]) broken[F_COUNT] = 0;
  double w = 1;
  a->broken = 0;
  for (int k = 0; k < NFACT; k++) if (broken[k]) a->broken |= 1u << k;
  for (int k = 0; k < NFACT; k++) if (broken[k]) w *= k == F_NCOL || k == F_PARTS || k == F_BLOBS ? 0.3 : 0.12;
  return w;
}
/* One unit of length costs a rule a third of its weight. An answer that many
 * different rules give counts a little more. Both numbers were set on practice
 * puzzles, where anything from 0.35 to 0.5 per unit did about as well. */
static double weigh(void) {
  double tot = 0;
  for (int k = 0; k < na; k++) A[k].w = 0;
  for (int i = 0; i < nv; i++) { double w = 1; for (int d = vcost[i] - bestcost; d > 0; d--) w *= 0.670320; A[vans[i]].w += w; }
  common();
  for (int k = 0; k < na; k++) { A[k].w *= doubt(&A[k]) * pow(A[k].votes, 0.15); tot += A[k].w; }
  return tot;
}
static int top(void) { int b = -1; for (int k = 0; k < na; k++) if (A[k].w > 0 && (b < 0 || A[k].w > A[b].w)) b = k; return b; }

/* ---- output -------------------------------------------------------------- */

static char *js;
static int jlen, jcap;
static void jput(const char *s) { while (*s && jlen + 1 < jcap) js[jlen++] = *s++; js[jlen] = 0; }
static void jint(int v) { char b[16]; snprintf(b, sizeof b, "%d", v); jput(b); }
static void jpic(int f) {
  const Pic *p = &PC[F[f].pic];
  if (p->kind == 1) { jput("{\"colour\":"); jint(p->val[0]); jput("}"); return; }
  int path[64], n = 0;
  for (int s = p->st; s > 0; s = st[s].par) path[n++] = st[s].op;
  jput(p->kind ? "{\"value\":[" : "{\"picture\":[");
  while (n--) { jput("\""); for (const char *c = ops[path[n]].name; *c; c++) { char b[2] = {*c, 0}; if (*c == '\\') jput("\\\\"); else jput(b); } jput(n ? "\"," : "\""); }
  jput("]}");
}
static void jprog(const Prog *p) {
  if (p->kind == 0) {
    jput("{\"kind\":\"cases\",\"cases\":[");
    for (int i = 0; i < p->n; i++) {
      if (i) jput(",");
      jput("{\"if\":"); jpic(p->s[i].f);
      if (p->s[i].c < 0) jput(p->s[i].neg ? ",\"is\":\"blank\"" : ",\"is\":\"filled\"");
      else { jput(p->s[i].neg ? ",\"is not\":" : ",\"is\":"); jint(p->s[i].c); }
      jput(",\"then\":"); jpic(p->s[i].t); jput("}");
    }
    jput("],\"else\":"); jpic(p->last); jput("}");
    return;
  }
  jput(p->kind == 1 ? "{\"kind\":\"map\",\"of\":[" : "{\"kind\":\"table\",\"of\":[");
  jpic(p->s[0].f);
  if (p->kind == 2) { jput(","); jpic(p->s[1].f); }
  jput("],\"table\":[");
  int c = 0;
  for (int x = 0; x < 100; x++) if (p->map[x] < 10) {
    if (c++) jput(",");
    jput("["); jint(x / 10); if (p->kind == 2) { jput(","); jint(x % 10); } jput(","); jint(p->map[x]); jput("]");
  }
  jput("]}");
}

/* ---- entry points -------------------------------------------------------- */

int pieces_setup(int megabytes) { /* working memory, at least 32 MB; the first call that succeeds decides */
  if (ar) return 1;
  acap = (size_t)(megabytes < 32 ? 32 : megabytes) << 20;
  ar = malloc(acap);
  st = malloc(sizeof(State) * MAXST); htab = malloc(sizeof(int) << HBITS); nxt = malloc(sizeof(int) * MAXST); stamp = calloc(MAXST, sizeof(int));
  sthash = malloc(sizeof(u64) * MAXST); done = malloc(MAXST); lead = malloc(sizeof(Lead) * MAXST); kids = malloc(sizeof(int) * MAXL * 16);
  PC = malloc(sizeof(Pic) * MAXPIC); F = malloc(sizeof(Feat) * (MAXF + 1)); P = malloc(sizeof(Pred) * MAXP);
  A = malloc(sizeof(Ans) * MAXA); vcost = malloc(sizeof(int) * MAXV); vans = malloc(sizeof(int) * MAXV);
  if (!(ar && st && htab && nxt && stamp && sthash && done && lead && kids && PC && F && P && A && vcost && vans)) {
    free(ar); free(st); free(htab); free(nxt); free(stamp); free(sthash); free(done); free(lead); free(kids); free(PC); free(F); free(P); free(A); free(vcost); free(vans);
    ar = 0;
    return 0;
  }
  init_ops();
  for (int o = 0; o < nops; o++) if (!ops[o].w[0]) { ops[o].w[0] = ops[o].w[1] = ops[o].cost; }
  return 1;
}
static const u8 *rd(const u8 *b, Img *o) { /* one grid: height, width, cells. 0 if it is not one */
  if (!b || b[0] < 1 || b[1] < 1 || b[0] > MAXS || b[1] > MAXS) return 0;
  o->h = b[0]; o->w = b[1]; o->x = o->y = 0;
  int n = o->h * o->w;
  o->p = al(n);
  if (!o->p) return 0;
  memcpy(o->p, b + 2, n);
  for (int i = 0; i < n; i++) if (o->p[i] > 9) return 0;
  return b + 2 + n;
}

/* What the examples in view say about sizes: 0 if every grid keeps its size, else
 * the one size their outputs share, else -1. It decides which operations are tried. */
static int sizes(void) {
  int keep = 1, one = 1;
  const Img *o = &OUT[view[0]];
  for (int u = 0; u < nview; u++) {
    const Img *a = &CAN[view[u]], *b = &OUT[view[u]];
    if (b->h != a->h || b->w != a->w) keep = 0;
    if (b->h != o->h || b->w != o->w) one = 0;
  }
  return keep ? 0 : one ? o->h * 64 + o->w : -1;
}
static size_t draw(size_t base, int size, long budget) { /* all pictures, from scratch. Returns where they end in memory */
  apos = base; oom = 0; work = 0; nst = 0;
  memset(htab, 0, sizeof(int) << HBITS);
  for (int c = 0; c <= MAXCOST; c++) bhead[c] = btail[c] = -1;
  CSAME = !size;
  WS = WG[!CSAME];
  CH = CW = 0;
  if (size > 0) set_window(size / 64, size % 64);
  enumerate(budget);
  oom = 0;
  return apos;
}

/* in: number of examples, number of tests, then height, width, cells for each
 * example's input and output, then each test input. budget: cell operations to
 * spend on the search. check: also hide each example in turn and see whether
 * the others predict it. out: JSON. Returns its length, 0 on bad input. */
int pieces_solve(const u8 *in, int budget_m, int check, char *out, int cap) {
  if (!ar && !pieces_setup(MEGA)) return 0;
  apos = 0; oom = 0;
  NT = in[0]; NQ = in[1]; NE = NT + NQ;
  if (NT < 1 || NQ < 1 || NE > MAXE) return 0;
  in += 2;
  for (int e = 0; e < NT; e++) { in = rd(in, &CAN[e]); in = rd(in, &OUT[e]); }
  for (int e = NT; e < NE; e++) in = rd(in, &CAN[e]);
  if (!in) return 0;
  long budget = (long)budget_m * 1000000L;
  size_t base = apos, drawn = 0;
  int hits = 0, tried = 0, have = -2; /* have: the sizes that the pictures in memory were drawn for */
  double cvshare = 0;
  nview = NT;
  for (int e = 0; e < NT; e++) view[e] = e;
  int all = sizes();
  /* Hide each example in turn: nothing here may look at its output. If the others
   * say something else about sizes, they need pictures of their own; those go first. */
  if (check && NT > 1) for (int own = 1; own >= 0; own--) for (int k = 0; k < NT; k++) {
    nview = 0; nask = 1; ask[0] = k;
    for (int e = 0; e < NT; e++) if (e != k) view[nview++] = e;
    int size = sizes();
    if ((size != all) != own) continue;
    if (size != have) drawn = draw(base, have = size, budget);
    apos = drawn; oom = 0;
    tried++;
    pictures();
    oom = 0;
    na = nv = 0;
    if (!make_view()) continue;
    rules();
    double tot = weigh();
    int b = top();
    if (b >= 0 && A[b].th[0] == OUT[k].h && A[b].tw[0] == OUT[k].w && !memcmp(A[b].cells, OUT[k].p, (size_t)OUT[k].h * OUT[k].w)) { hits++; cvshare += A[b].w / tot; }
  }
  nview = NT; nask = NQ;
  for (int e = 0; e < NT; e++) view[e] = e;
  for (int q = 0; q < NQ; q++) ask[q] = NT + q;
  if (all != have) drawn = draw(base, all, budget);
  for (int pass = 0; pass < (GUIDE ? 2 : 1); pass++) { /* look again only if there is no rule, or only a long one */
    if (pass && nv && bestcost <= WEAK) break;
    apos = drawn; oom = 0;
    if (pass) guided(budget / 100 * GUIDE);
    oom = 0;
    pictures();
    oom = 0;
    na = nv = 0;
    if (make_view()) rules();
  }
  double tot = weigh();
  js = out; jcap = cap; jlen = 0;
  char s[96];
  snprintf(s, sizeof s, "{\"pictures\":%d,\"features\":%d,\"rules\":%d,\"work\":%d,", nst, npic, nv, (int)(work >> 10)); jput(s);
  snprintf(s, sizeof s, "\"hidden\":[%d,%d,%.4f],\"answers\":[", hits, tried, hits ? cvshare / hits : 0.0); jput(s);
  for (int r = 0; r < 3; r++) {
    int b = top();
    if (b < 0) break;
    if (r) jput(",");
    snprintf(s, sizeof s, "{\"share\":%.4f,\"cost\":%d,\"votes\":%d,\"rule\":", A[b].w / tot, A[b].best.cost, A[b].votes); jput(s);
    jprog(&A[b].best);
    jput(",\"grids\":[");
    const u8 *c = A[b].cells;
    for (int q = 0; q < NQ; q++) {
      jput(q ? ",[" : "[");
      for (int i = 0; i < A[b].th[q]; i++) { jput(i ? ",[" : "["); for (int j = 0; j < A[b].tw[q]; j++) { if (j) jput(","); jint(*c++); } jput("]"); }
      jput("]");
    }
    jput("]}");
    A[b].w = 0;
  }
  jput("]}");
  return jlen;
}

/* Redo one picture from scratch on one grid (height, width, cells). path:
 * operation names joined by '\n'. canvas != 0 pastes the result back onto a
 * blank grid of the input's size. Writes height, width, cells. Returns 1, 0 if
 * an operation does not apply, -1 for an unknown operation. */
int pieces_render(const char *path, const u8 *grid, int canvas, u8 *out) {
  if (!ar && !pieces_setup(MEGA)) return 0;
  apos = 0; oom = 0; NE = 1; NT = 1; NQ = 0; CH = CW = 0;
  if (!rd(grid, &CAN[0])) return 0;
  State s, t;
  memset(&s, 0, sizeof s);
  s.im[0] = &CAN[0]; s.n[0] = 1;
  while (*path) {
    char b[48];
    int n = 0, o, h, w;
    while (*path && *path != '\n' && n < 47) b[n++] = *path++;
    b[n] = 0;
    if (*path == '\n') path++;
    if (sscanf(b, "window %dx%d", &h, &w) == 2) { if (h < 1 || w < 1 || h > MAXS || w > MAXS) return -1; set_window(h, w); }
    for (o = 0; o < nops; o++) if (!strcmp(ops[o].name, b)) break;
    if (o == nops) return -1;
    if (ops[o].kind != II && (ops[o].kind == LI || ops[o].kind == LL) != s.list) return 0;
    memset(&t, 0, sizeof t);
    apply(&s, o, &t); /* a blank result is fine here */
    if (oom || !t.n[0]) return 0;
    s = t;
  }
  if (s.list) return 0;
  const Img *a = s.im[0], *c = &CAN[0];
  if (canvas && (a->h != c->h || a->w != c->w)) {
    out[0] = c->h; out[1] = c->w;
    memset(out + 2, 0, (size_t)c->h * c->w);
    for (int i = 0; i < a->h; i++) for (int j = 0; j < a->w; j++) if (INB(c, a->x + i, a->y + j)) out[2 + (a->x + i) * c->w + a->y + j] = AT(a, i, j);
  } else { out[0] = a->h; out[1] = a->w; memcpy(out + 2, a->p, (size_t)a->h * a->w); }
  return 1;
}

int pieces_ops(char *out, int cap) { /* every operation name, one per line */
  init_ops();
  js = out; jcap = cap; jlen = 0;
  for (int o = 0; o < nops; o++) { jput(ops[o].name); jput("\n"); }
  return nops;
}
