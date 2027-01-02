/* Random tasks for the picture-search core, meant for a build with
 * -fsanitize=address,undefined. Usage: fuzz_pieces SEED TASKS BUDGET MEGABYTES.
 * A few tasks are as large as a request can be, and little memory makes the
 * search run out of it. The harness only checks that nothing is read or written
 * out of bounds and that the output is closed. */
#include "../engine/native/pieces.c"

static unsigned long long rs;
static int rnd(int n) { rs ^= rs << 13; rs ^= rs >> 7; rs ^= rs << 17; return (int)(rs % (unsigned)n); }

static int grid(u8 *b, int h, int w, int style) { /* noise, sparse dots, blocks or a frame */
  b[0] = h; b[1] = w;
  u8 *c = b + 2;
  int colours = 1 + rnd(9);
  for (int i = 0; i < h * w; i++) c[i] = style == 0 ? rnd(10) : style == 1 ? (rnd(6) ? 0 : 1 + rnd(colours)) : 0;
  if (style >= 2) for (int k = 1 + rnd(5); k--;) {
    int r = rnd(h), s = rnd(w), hh = 1 + rnd(h - r), ww = 1 + rnd(w - s), x = rnd(colours + 1);
    for (int i = r; i < r + hh; i++) for (int j = s; j < s + ww; j++)
      if (style == 2 || i == r || j == s || i == r + hh - 1 || j == s + ww - 1) c[i * w + j] = x;
  }
  return 2 + h * w;
}

int main(int argc, char **argv) {
  static u8 in[2 + 32 * (2 + 900)], shown[2 + 900];
  static char out[1 << 20], path[256];
  rs = 88172645463325252ULL ^ (argc > 1 ? strtoull(argv[1], 0, 10) * 0x9E3779B97F4A7C15ULL : 0);
  int tasks = argc > 2 ? atoi(argv[2]) : 100, budget = argc > 3 ? atoi(argv[3]) : 3, answered = 0;
  if (!pieces_setup(argc > 4 ? atoi(argv[4]) : 192)) return 2;
  for (int t = 0; t < tasks; t++) {
    int huge = t % 25 == 0, nt = huge ? 15 : 1 + rnd(5), nq = huge ? 1 : 1 + rnd(3), n = 2, same = huge || rnd(2), style = rnd(4), big = rnd(8) ? 12 : 30;
    int h = huge ? 30 : 1 + rnd(big), w = huge ? 30 : 1 + rnd(big), a = rnd(nops), b = rnd(nops), two = rnd(2);
    snprintf(path, sizeof path, two ? "%s\n%s" : "%s", ops[a].name, ops[b].name);
    in[0] = nt; in[1] = nq;
    for (int e = 0; e < nt; e++) {
      if (!same) { h = 1 + rnd(big); w = 1 + rnd(big); }
      u8 *g = in + n;
      n += grid(g, h, w, style);
      int ok = huge ? pieces_render("mirror", g, 0, shown) == 1 : rnd(10) && pieces_render(path, g, rnd(2), shown) == 1; /* mostly outputs a rule can explain, sometimes noise */
      if (ok) { memcpy(in + n, shown, 2 + shown[0] * shown[1]); n += 2 + shown[0] * shown[1]; }
      else n += grid(in + n, 1 + rnd(big), 1 + rnd(big), rnd(4));
    }
    for (int q = 0; q < nq; q++) n += grid(in + n, same ? h : 1 + rnd(big), same ? w : 1 + rnd(big), style);
    int len = pieces_solve(in, budget, rnd(4) == 0, out, sizeof out);
    if (len < 2 || out[len - 1] != '}' || out[len - 2] != ']') { fprintf(stderr, "task %d: output is not closed\n", t); return 1; }
    answered += strstr(out, "\"share\"") != 0;
  }
  printf("%d tasks, %d answered\n", tasks, answered);
  return 0;
}
