// Tries every order of events for the root slots, for the rule in ../README.md. Nothing is random, and it leaves out pages and the log.
//
//   clang++ -O3 -march=native -DNS=5 -o slots slots.cpp && ./slots 150     # stops at 150 million situations. Four slots take seconds, and need no number
//
// THE RULE. A root's number is a pair: the opening that wrote it, and a count within that opening.
//   Which slot. Never one of the two that hold the newest roots. Of the others, an empty or a damaged one, and else the one with the oldest root.
//   A slot that can't be read may hold one of the two newest. If the two newest that it can read are less than one opening apart, or one is
//   a copy of the other for the next opening, that doesn't matter any more. Then it's the first one to be written over. If only a part of a slot
//   comes back, that's a slot that can't be read too, and not a damaged one.
//   1. Flush. Then read every slot once, straight from the disk. Two that can't be read: refuse.
//   2. Go on from the newest root. Save it again for a new opening, with the same count, in two slots. Then the pages of every older root are free.
//   3. Make the log's changes again and save the new root in two slots. Then the pages of the root from step 2 are free too.
//   4. A slot whose flush fails isn't used or counted again in this run. While opening, take another one. While running, stop.
//   5. While running, a tidy-up takes two slots and a small save takes one. It never reads a slot again. By now no slot is left that it couldn't
//      read: they've all been written over, or failed.
//
// THE DISK. Each slot has what a power cut leaves (`disk`) and what a direct read shows (`now`). They differ while a write isn't flushed, or
// after a flush that failed: then it has landed, is torn, is as it was, or is only in the disk's own memory. A flush that works saves the slot
// that was just written. What an earlier failed flush left may still turn out torn or gone, and the next read shows that.
// The program can be killed after every write and every flush, and the power can go whenever nobody runs it (that covers every other moment too,
// because a kill changes nothing on the disk). At each opening, any one slot can be unreadable. It may come back later, or stay unreadable after
// it was written over, and the program doesn't look. Any one slot can break for good, at any time. Every flush after a write to it fails, and the write never lands.
//
// A STATE is what a root points at. Once the rule lets others use a root's pages, that state is dead.
//
// WHAT'S CHECKED, in every state that can be reached:
//   wrong    some power cut leaves no root, or a newest root whose state is dead
//   shut     no more slots are at fault than there may be (one, or from five slots on one that's broken and one that can't be read), and opening or
//            a save finds no slot to write to. Or opening refuses, and only one slot was ever at fault
//   left     a slot that couldn't be read is still there once the database is open, and nothing knows that it's bad
//   again    no more slots are at fault than there may be, and a running database stops at the broken slot, opens, and stops there again
//   refused  opening refuses, because two slots can't be read, or because the newest root that it can read is dead
//
// SETTINGS, from the environment. Without any, it's the rule as it should be.
//   TORN_ERR=1  a torn slot gives a read error, as on some hard disks. Without it, it reads as damaged.
//   CUTS=1      a healthy disk: no flush fails, nothing breaks, and only torn slots can't be read. Then `refused` has to be 0.
//   NOBREAK=1   no slot breaks for good.
//   STEADY=1    a flush only fails after a write to a broken slot.
//   READS=1     every slot can always be read.
//   RANGE=3     numbers are plain, and a new opening only adds 3. So a run saves far more roots than that. Without it, a run never gets to the
//               next range, and that's 2^32 saves away.
//   INAROW=1     only one order: an opening and two small saves that work, a small save whose flush fails and leaves half a root on the disk that
//               still shows the whole one, and then opening after opening whose root flush fails. It says how many failed in a row.
// Rules with something left out, which have to be noticed:
//   NOFLUSH=1  opening doesn't flush first           KEEP=1     only the newest one is left alone, not two (KEEP=0: none)
//   NOJUMP=1   step 2 counts on in the old opening    ONE=1      a new state's root goes in one slot
//   COUNT=1    a copy counts though its flush failed  NOAVOID=1  a slot that failed is used again
//   FIRST=1    a slot that can't be read is always written over first, as if it were a damaged one
//   MENDLAST=1 a slot that can't be read is never written over in step 2
//   COUNT1=1   step 2 starts counting at 1 again
//   ANYSLOT=1  takes any slot but the two newest, not the oldest       LOOSE=1    one opening apart is always near enough
//   LETGO=1    the older pages are free when a new root is in one slot
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>
#ifndef NS
#define NS 5
#endif
using namespace std;
typedef uint16_t R;  // 0 empty, 1 torn, else a root: a generation and a state
static const R E = 0, D = 1;
static const int DEAD = 31, NONE = 15;
static const int RANGE = getenv("RANGE") ? atoi(getenv("RANGE")) : 0, RUN1 = RANGE ? RANGE : 32;
static R root(int gen, int st) { return 0x8000 | st << 10 | gen; }
static bool is(R x) { return x >> 15; }
static int G(R x) { return x & 1023; }  // the opening * 32 + the count
static int S(R x) { return x >> 10 & 31; }
static bool on(const char* n) { return getenv(n) != nullptr; }
static const bool TORN = on("TORN_ERR"), CUTS = on("CUTS"), NOBREAK = on("NOBREAK"), STEADY = on("STEADY"), READS = on("READS"), INAROW = on("INAROW"), NOFLUSH = on("NOFLUSH"), NOJUMP = on("NOJUMP"), ONE = on("ONE"),
                  COUNT = on("COUNT"), NOAVOID = on("NOAVOID"), FIRST = on("FIRST"), MENDLAST = on("MENDLAST"), LOOSE = on("LOOSE"), ANYSLOT = on("ANYSLOT"), COUNT1 = on("COUNT1"), LETGO = on("LETGO");
static const int KEEP = getenv("KEEP") ? atoi(getenv("KEEP")) : 2;
enum { IDLE, COPY, NEW, RUN, SMALL, TIDY };  // nobody runs it; steps 2 and 3; running; a save of the same state; a tidy-up
static const char* NAMES[] = {"closed", "copy", "new", "running", "small save", "tidy-up"};
#pragma pack(push, 1)
struct St {
  R disk[NS], now[NS], gen;                     // and the number of the root that it's writing
  uint8_t dirty, broken, avoid;                 // not surely on the disk; can't be written; failed in this run
  uint8_t pc : 4, u : 4, at, st;                 // u: can't be read. at: written, and not flushed yet
  uint8_t fair : 1, once : 1, fails : 6, hurt : 1, saves : 3, bad : 4;  // bad: the one slot that has ever failed, or couldn't be read. hurt: another one has too.
  // fair: nothing went wrong in this run but one slot. once: the run before was, and stopped at the broken slot
};
struct Node { St s; uint32_t parent; };
#pragma pack(pop)
static vector<Node> nodes;
static vector<uint32_t> table_;
static uint64_t mask_;
static size_t LIMIT = 400;
static bool full = false;
static uint64_t lefts, wrong, shut, again, refused, opened, most_fails;

static void show(const St& s) {
  printf("  %-10s", NAMES[s.pc]);
  if (s.pc != IDLE) printf(" gen %d.%d state %d%s", s.gen / RUN1, s.gen % RUN1, s.st, s.fair ? " fair" : "");
  if (s.u != NONE) printf(" unreadable %d", s.u);
  if (s.at != NONE) printf(" wrote %d", s.at);
  if (s.avoid) printf(" avoids %x", s.avoid);
  if (s.broken) printf(" broken %x", s.broken);
  printf(" |");
  for (int i = 0; i < NS; i++) {
    auto p = [](R x) { if (x == E) printf("-"); else if (x == D) printf("torn"); else if (S(x) == DEAD) printf("%d.%d+", G(x) / RUN1, G(x) % RUN1); else printf("%d.%d:%d", G(x) / RUN1, G(x) % RUN1, S(x)); };
    printf(" ");
    p(s.now[i]);
    if (s.dirty >> i & 1) { printf("("); p(s.disk[i]); printf(")"); }
  }
  printf("\n");
}
static void trace(uint32_t i, const char* why, const St* last = nullptr) {
  printf("== %s\n", why);
  vector<uint32_t> path;
  for (; i != ~0u; i = nodes[i].parent) path.push_back(i);
  for (size_t k = path.size(); k--;) show(nodes[path[k]].s);
  if (last) show(*last);
  fflush(stdout);
}

// The same state with the smallest numbers. Only the order matters, and gaps up to 3: a rule only ever adds 1. The order of the slots doesn't
// matter, because every choice between equal ones is tried.
static void canon(St& s) {
  bool runs = s.pc != IDLE;
  if (!runs) { s.gen = 0; s.avoid = s.st = s.fair = 0; s.u = s.at = NONE; }
  if (s.pc == RUN) s.at = NONE;
  if (s.pc >= RUN) s.u = NONE;
  if (s.hurt) s.bad = NONE;
  int g[2 * NS + 1], n = 0;
  for (int i = 0; i < NS; i++) { if (is(s.disk[i])) g[n++] = G(s.disk[i]); if (is(s.now[i])) g[n++] = G(s.now[i]); }
  if (s.gen) g[n++] = s.gen;
  sort(g, g + n); n = unique(g, g + n) - g;
  int to[1024], run = 0, cs[2 * NS + 1], low[64] = {}, m = 0, count = 0;
  if (RANGE) for (int k = 0; k < n; k++) { run += k ? min(2 * RANGE + 3, g[k] - g[k - 1]) : 1; to[g[k]] = run; if (run > 1000) { printf("too many numbers\n"); exit(9); } }
  else {
  for (int k = 0; k < n; k++) cs[m++] = g[k] % RUN1;
  sort(cs, cs + m); m = unique(cs, cs + m) - cs;
  for (int k = 0; k < m; k++) low[cs[k]] = count += k ? min(3, cs[k] - cs[k - 1]) : 1;
  for (int k = 0; k < n; k++) { run += k ? min(3, g[k] / RUN1 - g[k - 1] / RUN1) : 1; to[g[k]] = run * RUN1 + low[g[k] % RUN1]; }
  if (run > 30 || count > 30) { printf("too many numbers\n"); exit(9); }
  }
  int sm[32]; fill(sm, sm + 32, -1); sm[DEAD] = DEAD; int next = 0;
  for (int k = 0; k < n; k++) {
    int low[2 * NS], m = 0;  // two states can have the same generation, and their order can't depend on the slots' order
    for (int i = 0; i < NS; i++) for (R x : {s.now[i], s.disk[i]}) if (is(x) && G(x) == g[k] && sm[S(x)] < 0) low[m++] = S(x);
    sort(low, low + m);
    for (int j = 0; j < m; j++) if (sm[low[j]] < 0) sm[low[j]] = next++;
  }
  if (runs) { if (sm[s.st] < 0) sm[s.st] = next++; s.st = sm[s.st]; }
  auto f = [&](R x) { return is(x) ? root(to[G(x)], sm[S(x)]) : x; };
  if (s.gen) s.gen = to[s.gen];
  struct K { uint64_t key; int i; } k[NS];
  for (int i = 0; i < NS; i++) {
    s.now[i] = f(s.now[i]); s.disk[i] = f(s.disk[i]);
    k[i] = {(uint64_t)s.now[i] << 24 | (uint64_t)s.disk[i] << 8 | (s.dirty >> i & 1) | (s.broken >> i & 1) << 2 | (s.avoid >> i & 1) << 3 | (s.u == i) << 4 | (s.at == i) << 5 | (s.bad == i) << 6, i};
  }
  sort(k, k + NS, [](const K& a, const K& b) { return a.key < b.key; });
  St t = s; t.dirty = t.broken = t.avoid = 0;
  for (int j = 0; j < NS; j++) {
    int i = k[j].i;
    t.now[j] = s.now[i]; t.disk[j] = s.disk[i];
    t.dirty |= (s.dirty >> i & 1) << j; t.broken |= (s.broken >> i & 1) << j; t.avoid |= (s.avoid >> i & 1) << j;
    if (s.u == i) t.u = j;
    if (s.at == i) t.at = j;
    if (s.bad == i) t.bad = j;
  }
  s = t;
}

// What a power cut can leave in this slot.
static int after_cut(const St& s, int i, R* o) {
  int n = 0; o[n++] = s.disk[i];
  if (s.dirty >> i & 1) { o[n++] = D; if (!(s.broken >> i & 1)) o[n++] = s.now[i]; }
  return n;
}
static bool can_be_wrong(const St& s) {
  R o[NS][3]; int n[NS], sure = -1;
  for (int i = 0; i < NS; i++) {
    n[i] = after_cut(s, i, o[i]);
    int low = 9999;
    for (int k = 0; k < n[i]; k++) low = min(low, is(o[i][k]) && S(o[i][k]) != DEAD ? G(o[i][k]) : -1);
    sure = max(sure, low);
  }
  if (sure < 0) return true;
  for (int i = 0; i < NS; i++) for (int k = 0; k < n[i]; k++) if (is(o[i][k]) && S(o[i][k]) == DEAD && G(o[i][k]) >= sure) return true;
  return false;
}
static uint64_t hashs(const St& s) {
  const uint8_t* p = (const uint8_t*)&s; uint64_t h = 1469598103934665603ull; size_t i = 0;
  for (; i + 8 <= sizeof s; i += 8) { uint64_t w; memcpy(&w, p + i, 8); h = (h ^ w) * 0x9E3779B97F4A7C15ull; h ^= h >> 32; }
  uint64_t w = 0; memcpy(&w, p + i, sizeof s - i); h = (h ^ w) * 0x9E3779B97F4A7C15ull; h ^= h >> 29; h *= 0xBF58476D1CE4E5B9ull; return h ^ h >> 32;
}
static const int CAP = 3;
// `canon` writes a gap of 3 for every gap of 3 or more. So when the next root counts on towards a higher number that's 3 away, that one may be
// 3 away or further. This adds the case where it's further.
static bool further(St& t, uint32_t parent) {
  if (parent == ~0u || t.pc == IDLE || t.pc == RUN || nodes[parent].s.pc == t.pc) return false;
  bool opening = t.pc == COPY; int by = opening ? RUN1 : 1, cap = RANGE ? 2 * RANGE + 3 : CAP, next = 9999;
  auto part = [&](int g) { return RANGE ? g : opening ? g / RUN1 : g % RUN1; };
  int base = RANGE ? t.gen - by : part(t.gen) - 1;
  for (int i = 0; i < NS; i++) for (R x : {t.now[i], t.disk[i]}) if (is(x) && part(G(x)) > base) next = min(next, part(G(x)));
  if (next != base + cap) return false;
  for (int i = 0; i < NS; i++) for (R* p : {&t.now[i], &t.disk[i]}) if (is(*p) && part(G(*p)) >= next) *p += by;
  return true;
}
static void put(St s, uint32_t parent);
static void add(St s, uint32_t parent) { St t = s; if (further(t, parent)) put(t, parent); put(s, parent); }
static void put(St s, uint32_t parent) {
  canon(s);
  if (s.pc == IDLE && can_be_wrong(s)) { if (wrong++ < 1) trace(parent, "WRONG: a power cut can leave no root, or a newest one that's dead", &s); return; }
  uint64_t h = hashs(s) & mask_;
  while (table_[h] != ~0u) { if (!memcmp(&nodes[table_[h]].s, &s, sizeof s)) return; h = (h + 1) & mask_; }
  if (nodes.size() >= LIMIT) { full = true; return; }
  table_[h] = nodes.size(); nodes.push_back({s, parent});
}
static void killed(St s, uint32_t from) { if (INAROW) return; s.pc = IDLE; s.once = 0; add(s, from); }
static void dies(St& s, int keep) {  // nothing keeps the pages of any other state any more
  for (int i = 0; i < NS; i++) for (R* p : {&s.now[i], &s.disk[i]}) if (is(*p) && S(*p) != keep) *p = root(G(*p), DEAD);
}
static int new_state(const St& s) {
  bool used[32] = {}; used[s.st] = true;
  for (int i = 0; i < NS; i++) for (R x : {s.now[i], s.disk[i]}) if (is(x)) used[S(x)] = true;
  int k = 0; while (used[k]) k++;
  return k;
}

// ------------------------------------------------------------------------------------------------------------------------------- THE RULE
// What the program knows. It read every slot once, and since then it only goes by what it wrote. `now` is the same thing, but for the slots that
// failed, and it never looks at those again.
static bool readable(const St& s, int i) { return i != s.u && !(TORN && s.now[i] == D); }
static bool usable(const St& s, int i) { return !(s.avoid >> i & 1); }
static int copies(const St& s, int gen) {
  int n = 0;
  for (int i = 0; i < NS; i++) if ((usable(s, i) || COUNT) && readable(s, i) && is(s.now[i]) && G(s.now[i]) == gen) n++;
  return n;
}
// Which slots the next root may go in. Every one of these has to be right.
static int pick(const St& s, int* o) {
  int n = 0, first = -1, second = -1, low = 9999, spare = 0;
  auto num = [&](int i) { return is(s.now[i]) ? G(s.now[i]) : 0; };
  auto may = [&](int i) { return usable(s, i) && readable(s, i); };
  for (int i = 0; i < NS; i++) if (may(i) && num(i)) { int g = num(i); if (g > first) { second = first; first = g; } else if (g > second) second = g; }
  int sf = -1, ss = -2; for (int i = 0; i < NS; i++) if (may(i)) { if (num(i) == first) sf = S(s.now[i]); if (num(i) == second) ss = S(s.now[i]); }
  if (FIRST || (second > 0 && (first - second < RUN1 || (first - second == RUN1 && (sf == ss || LOOSE))) && !(MENDLAST && s.pc == COPY)))
    for (int i = 0; i < NS; i++) if (usable(s, i) && !readable(s, i)) o[n++] = i;
  if (n) return n;
  if (second < 0) second = first;
  int keep = KEEP == 2 ? second : KEEP == 1 ? first : 9999;
  for (int i = 0; i < NS; i++) if (may(i)) spare += num(i) >= keep;
  bool more = spare > KEEP;  // more copies than it has to leave alone
  for (int i = 0; i < NS; i++) if (may(i) && num(i) != s.gen && (num(i) < keep || (more && num(i) == keep))) low = min(low, num(i));
  for (int i = 0; i < NS; i++) if (may(i) && (num(i) == low || (ANYSLOT && num(i) != s.gen && num(i) < keep))) o[n++] = i;
  return n;
}
// Slot i was at fault.
static void blame(St& s, int i) { if (s.bad == NONE) s.bad = i; else if (s.bad != i) s.hurt = 1; }
static void starts(St& s, int pc, int gen, int st) { s.pc = pc; s.gen = gen; s.st = st; }

static bool left(const St& s) { for (int i = 0; i < NS; i++) if (usable(s, i) && !readable(s, i)) return true; return false; }
// This root is in as many slots as it has to be.
static void done(St s, uint32_t from) {
  switch (s.pc) {
    case COPY: dies(s, s.st); killed(s, from); starts(s, NEW, s.gen + 1, new_state(s)); break;
    case NEW: dies(s, s.st); s.pc = RUN; opened++; if (left(s) && lefts++ < 1) trace(from, "LEFT: a slot that can't be read is still there"); break;
    case TIDY: dies(s, s.st); s.pc = RUN; break;
    case SMALL: s.pc = RUN; break;
  }
  killed(s, from); add(s, from);
}
static void writes(const St& s, uint32_t from) {
  int want = s.pc == SMALL || (ONE && (s.pc == NEW || s.pc == TIDY)) ? 1 : 2, o[NS], n = 0;
  if (copies(s, s.gen) < want) {
    n = pick(s, o);
    if (!n && s.fair && shut++ < 1) trace(from, "SHUT: no slot left to write to");
    if (!n) { killed(s, from); return; }
  }
  if (!n) { done(s, from); return; }
  for (int k = 0; k < n; k++) {
    St t = s; int i = o[k];
    t.now[i] = root(s.gen, s.st); t.dirty |= 1 << i; t.at = i;
    killed(t, from); add(t, from);
  }
}
// ----------------------------------------------------------------------------------------------------------------------------------------

// Every way that slots which aren't surely saved can end up. `works`: the one just written is saved, and nothing stays unsure.
static void outcomes(const St& s, bool works, vector<St>& out) {
  out.assign(1, s);
  for (int i = 0; i < NS; i++) if (s.dirty >> i & 1) {
    vector<St> n; bool broken = s.broken >> i & 1;
    for (St t : out) {
      St x = t; x.dirty &= ~(1 << i);
      x.disk[i] = x.now[i]; if (!broken) n.push_back(x);
      if (works && i == s.at) continue;
      x.now[i] = x.disk[i] = D; n.push_back(x);
      x.now[i] = x.disk[i] = t.disk[i]; n.push_back(x);
      if (!works) n.push_back(t);
    }
    out.swap(n);
  }
}
static void flushes(const St& s, uint32_t from) {
  vector<St> o; bool running = s.pc == SMALL || s.pc == TIDY, forced = s.broken >> s.at & 1;
  bool goes_well = INAROW && !s.fails && (s.pc != SMALL || s.saves < 2);
  if (!forced && (!INAROW || goes_well)) {
    outcomes(s, true, o);
    for (St& t : o) {
      t.at = NONE;
      if (INAROW && s.pc == SMALL) t.saves++;
      if (s.u == s.at) t.u = NONE;  // as far as the program knows. At the next opening any slot can be unreadable, so this one too
      if (LETGO && (s.pc == NEW || s.pc == TIDY)) dies(t, s.st);
      killed(t, from); add(t, from);
    }
  }
  if (goes_well || (!forced && (CUTS || STEADY))) return;
  outcomes(s, false, o);
  for (St& t : o) {
    blame(t, s.at);
    if (!forced) { t.fair = 0; t.once = 0; }
    if (INAROW) {
      if (s.pc == SMALL) { if (!(t.now[s.at] == s.now[s.at] && t.dirty >> s.at & 1)) continue; t.disk[s.at] = D; }  // it shows the root, and the disk has half
      if (t.fails < 60) t.fails++;
      if (t.fails > most_fails) most_fails = t.fails;
    }
    t.at = NONE; if (!NOAVOID) t.avoid |= 1 << s.at;
    if (running) {
      if (t.fair && t.once) { if (again++ < 1) trace(from, "AGAIN: stops at the broken slot each time"); }
      t.once = t.fair; t.pc = IDLE; add(t, from);
      continue;
    }
    if (INAROW) { t.pc = IDLE; add(t, from); continue; }
    killed(t, from); add(t, from);
  }
}

static void opens(const St& s, uint32_t from) {
  int torn = 0, which = NONE;
  if (TORN) for (int i = 0; i < NS; i++) if (s.now[i] == D) { torn++; which = i; }
  if (torn > 1) { if (refused++ < 1) trace(from, "REFUSED: two slots can't be read"); return; }
  for (int u = -1; u < NS; u++) {
    if (u >= 0 && (CUTS || INAROW || READS)) break;
    if (torn && u >= 0) { if (u != which && refused++ < 1) trace(from, "REFUSED: two slots can't be read"); continue; }
    St t = s; t.u = torn ? which : u < 0 ? NONE : u;
    if (u >= 0) blame(t, u);
    int gen = -1; bool dead = false;
    for (int i = 0; i < NS; i++) if (readable(t, i) && is(t.now[i])) gen = max(gen, G(t.now[i]));
    for (int i = 0; i < NS; i++) if (readable(t, i) && is(t.now[i]) && G(t.now[i]) == gen) { t.st = S(t.now[i]); dead |= t.st == DEAD; }
    if ((gen < 0 || dead) && !t.hurt && shut++ < 1) trace(from, "SHUT: it refuses, and only one slot was ever at fault", &t);
    if (gen < 0 || dead) { if (refused++ < 1) trace(from, t.u == NONE ? "REFUSED, with every slot readable" : "REFUSED: the newest root that it can read is dead"); continue; }
    starts(t, COPY, NOJUMP ? gen + 1 : COUNT1 ? (gen / RUN1 + 1) * RUN1 + 1 : gen + RUN1, t.st);
    t.avoid = 0; t.fair = t.u == NONE || NS > 4 || s.broken >> t.u & 1 || !s.broken; t.once = s.once && t.fair;
    if (NOFLUSH) for (int i = 0; i < NS; i++) if (!(t.dirty >> i & 1)) t.now[i] = t.disk[i];
    add(t, from);
  }
}
static void step(uint32_t at) {
  St s = nodes[at].s;
  if (!s.broken && !NOBREAK && !CUTS && !INAROW) for (int i = 0; i < NS; i++) {
    St t = s; t.broken = 1 << i; t.once = 0; blame(t, i);
    if (NS <= 4 && (s.avoid & ~t.broken || (s.u != NONE && s.u != i))) t.fair = 0;
    add(t, at);
  }
  if (s.pc == IDLE) {
    // The first flush of the next opening can fail too, any number of times. What that leaves is something that the power going leaves as well, so
    // it isn't tried by itself.
    if (!s.dirty || NOFLUSH) opens(s, at);
    if (!s.dirty) return;
    vector<St> o(1, s);
    for (int i = 0; i < NS; i++) if (s.dirty >> i & 1) {
      vector<St> n; R x[3]; int k = after_cut(s, i, x);
      for (St t : o) for (int j = 0; j < k; j++) { t.now[i] = t.disk[i] = x[j]; n.push_back(t); }
      o.swap(n);
    }
    for (St& t : o) { t.dirty = 0; add(t, at); }
  } else if (s.pc == RUN) {
    killed(s, at);
    St a = s; starts(a, SMALL, s.gen + 1, s.st); add(a, at);
    if (INAROW) return;
    a = s; starts(a, TIDY, s.gen + 1, new_state(s)); add(a, at);
  } else if (s.at == NONE) writes(s, at);
  else flushes(s, at);
}
int main(int n, char** a) {
  if (n > 1) LIMIT = atol(a[1]);  // millions of states
  LIMIT *= 1000000; mask_ = 1; while (mask_ < LIMIT * 3 / 2) mask_ <<= 1;
  table_.assign(mask_, ~0u); mask_--; nodes.reserve(LIMIT);
  // A new database: the first root in two slots.
  St s; memset(&s, 0, sizeof s); s.bad = NONE; s.now[0] = s.disk[0] = s.now[1] = s.disk[1] = root(RUN1 + 1, 0); add(s, ~0u);
  size_t at = 0;
  for (; at < nodes.size() && !full; at++) { step(at); if (at % 20000000 == 19999999) { printf("  %zu done, %zu to do\n", at + 1, nodes.size() - at); fflush(stdout); } }
  printf("%d slots, %s: %zu states, left %llu, wrong %llu, shut %llu, again %llu, refused %llu, opened %llu", NS, full ? "STOPPED EARLY" : "every state", nodes.size(), (unsigned long long)lefts, (unsigned long long)wrong, (unsigned long long)shut, (unsigned long long)again, (unsigned long long)refused, (unsigned long long)opened);
  if (INAROW) printf(", %llu failed root flushes in a row", (unsigned long long)most_fails);
  printf("\n");
  return full ? 3 : lefts || wrong || shut || again || (CUTS && refused) ? 1 : 0;
}
