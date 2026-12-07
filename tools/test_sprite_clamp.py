"""Upscaled bilinear sprites must not sample beyond their own texels, and must
keep the game's texture mapping inside them.

Regression 1 (seams): at internal or 2D-overlay scales above 1x, the outer
sub-pixels of a bilinear sprite sampled past its outermost native sample. With
REPEAT wrapping the footprint reached the opposite edge of the texture (other
glyphs of a font page), drawing thin dashed seams along menu captions.

Regression 2 (minimap shimmer): an earlier fix compressed each sprite's
coordinates by a width-dependent factor. Scrolling tiled patterns clipped to
varying widths then changed scale every frame. The fix must leave the
mapping between the outermost native samples exactly as the game drew it.

The helpers under test are extracted from runtime/src/ps2_video.c. The clamp
gs.frag applies (clamp(tc, lo, hi) before the half-texel bilinear offset) is
modelled here. Fixtures are synthetic; the caption matches the AC4 menu
caption (276x32 pixels showing 491x64 texels, REPEAT on both axes)."""
from pathlib import Path
import os
import subprocess

root = Path(__file__).resolve().parents[1]
work = root / 'work' / 'sprite-clamp-tests'
work.mkdir(parents=True, exist_ok=True)
prefix = root.parent / 'toolchain/msys64/ucrt64'
if not prefix.exists():
    prefix = Path(os.environ.get('PS2_TOOLCHAIN', 'C:/msys64/ucrt64'))
env = os.environ.copy()
env['PATH'] = str(prefix / 'bin') + os.pathsep + env['PATH']

video = (root / 'runtime/src/ps2_video.c').read_text(encoding='utf-8')
start = video.index('typedef struct {\n    u32 seq;')
draw_type = video[start:video.index('} vk_draw;', start) + len('} vk_draw;')]
start = video.index('static int sprite_clamp_on')
helpers = video[start:video.index('static void snap_sprite_rows', start)]

frag = (root / 'runtime/shaders/gs.frag').read_text(encoding='utf-8')
clamp_line = 'tc = clamp(tc, v_uvb.xz, v_uvb.yw);'
assert clamp_line in frag, 'gs.frag no longer applies the sprite clamp'
assert frag.index(clamp_line) < frag.index('(f & (1u << 25)) != 0u) tc -= 0.5;'), \
    'gs.frag must clamp before the half-texel bilinear offset'
vert = (root / 'runtime/shaders/gs.vert').read_text(encoding='utf-8')
assert 'v_uvb = in_uvb;' in vert, 'gs.vert does not pass the clamp bounds'
mesh = (root / 'runtime/shaders/mesh.vert').read_text(encoding='utf-8')
assert 'v_uvb = vec4(0.0);' in mesh and '& ~(1u << 30)' in mesh, \
    'mesh.vert must feed gs.frag neutral clamp data'

source = r'''
#include "ps2_runtime.h"
#include "ps2_vk.h"
#include <math.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
''' + draw_type + '\n' + helpers + r'''
#define CHECK(c, ...) do { if (!(c)) { printf("FAIL: " __VA_ARGS__); puts(""); exit(1); } } while (0)

/* Two triangles of a GS sprite as vk_sprite emits them: q0 q1 q2, q0 q2 q3. */
static void sprite(ps2_vk_vertex v[6], float x0, float y0, float x1, float y1,
                   float s0, float t0, float s1, float t1, float q) {
    ps2_vk_vertex c[4];
    memset(c, 0, sizeof c);
    c[0].x = x0; c[0].y = y0; c[0].s = s0; c[0].t = t0;
    c[1].x = x1; c[1].y = y0; c[1].s = s1; c[1].t = t0;
    c[2].x = x1; c[2].y = y1; c[2].s = s1; c[2].t = t1;
    c[3].x = x0; c[3].y = y1; c[3].s = s0; c[3].t = t1;
    for (int i = 0; i < 4; i++) c[i].q = q, c[i].round_uv = PS2_VK_RUV_SPRITE;
    v[0] = c[0]; v[1] = c[1]; v[2] = c[2];
    v[3] = c[0]; v[4] = c[2]; v[5] = c[3];
}

/* The game's own linear mapping across one triangle, in vertex units. */
static float map_axis(const ps2_vk_vertex *o, int axis, float p) {
    float p0 = axis ? o[0].y : o[0].x, p1 = p0, c0 = axis ? o[0].t : o[0].s, c1 = c0;
    for (int j = 1; j < 3; j++) {
        float pj = axis ? o[j].y : o[j].x, cj = axis ? o[j].t : o[j].s;
        if (pj < p0) { p0 = pj; c0 = cj; }
        if (pj > p1) { p1 = pj; c1 = cj; }
    }
    return c0 + (p - p0) * (c1 - c0) / (p1 - p0);
}

/* What gs.frag samples at p (texel units, before the half-texel offset). */
static float shaded(const ps2_vk_vertex *o, int axis, float p, float scale) {
    float tc = map_axis(o, axis, p) * scale;
    if (o[0].round_uv & PS2_VK_RUV_CLAMP) {
        float lo = o[0].uvb[axis * 2], hi = o[0].uvb[axis * 2 + 1];
        tc = tc < lo ? lo : tc > hi ? hi : tc;
    }
    return tc;
}

static int lo_texel(float c) { return (int)floorf(c - 0.5f); }
static int hi_texel(float c) { return (int)floorf(c - 0.5f) + 1; }

/* Texels the native (1x) pixels of a span read: the reference footprint. */
static void native_range(const ps2_vk_vertex *o, int axis, float p0, float p1,
                         float scale, int *lo, int *hi) {
    *lo = 1 << 30; *hi = -(1 << 30);
    for (float p = p0 + 0.5f; p < p1; p += 1.0f) {
        float c = map_axis(o, axis, p) * scale;
        if (lo_texel(c) < *lo) *lo = lo_texel(c);
        if (hi_texel(c) > *hi) *hi = hi_texel(c);
    }
}

/* Does any sub-pixel of a k-times upscale read outside the native footprint? */
static int bleeds(const ps2_vk_vertex *o, int axis, float p0, float p1, int k,
                  float scale, int lo, int hi) {
    for (int i = 0; i < (int)((p1 - p0) * k); i++) {
        float c = shaded(o, axis, p0 + ((float)i + 0.5f) / (float)k, scale);
        if (lo_texel(c) < lo || hi_texel(c) > hi) return 1;
    }
    return 0;
}

static void apply(ps2_vk_vertex v[6], const vk_draw *d) {
    clamp_sprite_tri(v, d);
    clamp_sprite_tri(v + 3, d);
}

int main(int argc, char **argv) {
    vk_draw d;
    ps2_vk_vertex v[6], orig[6];
    memset(&d, 0, sizeof d);
    d.tex = 32;
    d.topology = PS2_VK_TRIANGLES;
    d.frag_flags = 0x02060004u;           /* the caption draw: bilinear, FST */
    d.tex_w = 512.0f; d.tex_h = 64.0f;

    if (argc > 1) {                       /* PS2_SPRITE_CLAMP=0 run */
        CHECK(!sprite_clamp_ok(&d), "PS2_SPRITE_CLAMP=0 did not disable the clamp");
        puts("PASS: PS2_SPRITE_CLAMP=0 disables the clamp");
        return 0;
    }

    CHECK(sprite_clamp_ok(&d), "a plain bilinear textured sprite was not selected");
    d.frag_flags |= 1u << 19;
    CHECK(!sprite_clamp_ok(&d), "a point-sampled sprite was selected");
    d.frag_flags = 0x02060004u | (1u << 24);
    CHECK(!sprite_clamp_ok(&d), "an RG shuffle was selected");
    d.frag_flags = 0x02060004u; d.tex_rt = 1;
    CHECK(!sprite_clamp_ok(&d), "a render-target copy was selected");
    d.tex_rt = 0; d.tex = 0xFFFF;
    CHECK(!sprite_clamp_ok(&d), "an untextured sprite was selected");
    d.tex = 32;

    /* Seams: the menu caption, 32 rows showing 64 rows of a REPEAT page. */
    sprite(orig, 72.0f, 351.0f, 348.0f, 383.0f, 0.0f, 0.0f, 491.0f, 64.0f, 1.0f);
    memcpy(v, orig, sizeof v);
    apply(v, &d);
    for (int tri = 0; tri < 2; tri++) {
        const ps2_vk_vertex *o = orig + tri * 3, *c = v + tri * 3;
        int ylo, yhi, xlo, xhi;
        native_range(o, 1, 351.0f, 383.0f, 1.0f, &ylo, &yhi);
        native_range(o, 0, 72.0f, 348.0f, 1.0f, &xlo, &xhi);
        CHECK(ylo >= 0 && yhi <= 63, "fixture: native rows should stay on the page (%d..%d)", ylo, yhi);
        CHECK(bleeds(o, 1, 351.0f, 383.0f, 5, 1.0f, ylo, yhi), "fixture no longer reproduces the 5x row bleed");
        CHECK(bleeds(o, 0, 72.0f, 348.0f, 5, 1.0f, xlo, xhi), "fixture no longer reproduces the 5x column bleed");
        for (int k = 2; k <= 8; k++) {
            CHECK(!bleeds(c, 1, 351.0f, 383.0f, k, 1.0f, ylo, yhi),
                  "triangle %d reads rows outside %d..%d at %dx", tri, ylo, yhi, k);
            CHECK(!bleeds(c, 0, 72.0f, 348.0f, k, 1.0f, xlo, xhi),
                  "triangle %d reads columns outside %d..%d at %dx", tri, xlo, xhi, k);
        }
        for (int j = 0; j < 3; j++)
            CHECK(c[j].x == o[j].x && c[j].y == o[j].y && c[j].s == o[j].s && c[j].t == o[j].t
                  && (c[j].round_uv & PS2_VK_RUV_CLAMP), "vertex %d: geometry/UV changed or flag missing", j);
    }

    /* Shimmer: tiles of one repeating pattern clipped to every width from 1 to
     * 40 pixels, minified 4 texels per pixel. Between the outermost native
     * samples the sampled coordinate must equal the game's mapping exactly,
     * so the pattern's scale cannot depend on how a tile is clipped. */
    for (int w = 1; w <= 40; w++) {
        float x0 = 100.0f, x1 = x0 + (float)w, s0 = 13.25f;
        sprite(orig, x0, 50.0f, x1, 58.0f, s0, 0.0f, s0 + 4.0f * (float)w, 32.0f, 1.0f);
        memcpy(v, orig, sizeof v);
        apply(v, &d);
        for (int i = 0; i < w * 8; i++) {
            float p = x0 + ((float)i + 0.5f) / 8.0f;
            float want = map_axis(orig, 0, p), got = shaded(v, 0, p, 1.0f);
            if (p >= x0 + 0.5f && p <= x1 - 0.5f)
                CHECK(got == want, "width %d: interior mapping changed at x=%.3f (%.4f vs %.4f)", w, p, got, want);
            else
                CHECK(fabsf(got - want) <= 2.0f + 1e-4f, "width %d: edge moved more than half a pixel", w);
        }
    }

    /* STQ sprite: bounds are in sampled texel units (s / q * texture size). */
    d.frag_flags = 0x02060000u;           /* bit 2 clear: STQ */
    d.tex_w = 256.0f; d.tex_h = 128.0f;
    sprite(orig, 0.0f, 0.0f, 16.0f, 8.0f, 0.0f, 0.0f, 0.5f, 0.25f, 2.0f);
    memcpy(v, orig, sizeof v);
    apply(v, &d);
    /* 16 px span 0..0.5 of s, /q=2, *256 = 0..64 texels; centres at 2 and 62. */
    CHECK(fabsf(v[0].uvb[0] - 2.0f) < 1e-4f && fabsf(v[0].uvb[1] - 62.0f) < 1e-4f,
          "STQ column bounds %.4f..%.4f", v[0].uvb[0], v[0].uvb[1]);
    CHECK(fabsf(v[0].uvb[2] - 1.0f) < 1e-4f && fabsf(v[0].uvb[3] - 15.0f) < 1e-4f,
          "STQ row bounds %.4f..%.4f", v[0].uvb[2], v[0].uvb[3]);
    sprite(orig, 0.0f, 0.0f, 16.0f, 8.0f, 0.0f, 0.0f, 0.5f, 0.25f, 0.0f);
    memcpy(v, orig, sizeof v);
    apply(v, &d);
    CHECK(!(v[0].round_uv & PS2_VK_RUV_CLAMP), "a sprite with q = 0 was clamped");
    d.frag_flags = 0x02060004u;

    /* Mirrored sprite: bounds are ordered low to high. */
    sprite(orig, 10.0f, 20.0f, 26.0f, 36.0f, 16.0f, 16.0f, 0.0f, 0.0f, 1.0f);
    memcpy(v, orig, sizeof v);
    apply(v, &d);
    CHECK(fabsf(v[0].uvb[0] - 0.5f) < 1e-4f && fabsf(v[0].uvb[1] - 15.5f) < 1e-4f
          && fabsf(v[0].uvb[2] - 0.5f) < 1e-4f && fabsf(v[0].uvb[3] - 15.5f) < 1e-4f,
          "mirrored bounds are not the native centres in order");

    /* One native row tall: every sub-row samples that row's native centre. */
    sprite(orig, 0.0f, 5.0f, 8.0f, 6.0f, 0.0f, 3.0f, 8.0f, 4.0f, 1.0f);
    memcpy(v, orig, sizeof v);
    apply(v, &d);
    CHECK(v[0].uvb[2] == 3.5f && v[0].uvb[3] == 3.5f, "a one-row sprite does not sample its native centre");

    /* The renderer's pass writes into the frame's mapped, write-combined
     * upload buffer. Reading that back costs milliseconds on screens with
     * thousands of sprites (the briefing map), so fix_sprite_tri must read
     * only its cached source: an upload buffer full of NaNs cannot change
     * the result, and the source is left alone. */
    {
        ps2_vk_vertex src[3], keep[3], dst[3], want[3];
        sprite(orig, 10.0f, 20.3f, 26.0f, 36.6f, 0.0f, 0.0f, 16.0f, 16.0f, 1.0f);
        memcpy(src, orig, sizeof src);
        memcpy(keep, src, sizeof keep);
        memset(dst, 0xFF, sizeof dst);
        fix_sprite_tri(src, dst, &d);
        CHECK(!memcmp(src, keep, sizeof src), "fix_sprite_tri modified its source");
        /* Expected: rows snapped to whole output pixels 20..37, t moved along
         * the game's mapping, then clamped. */
        memcpy(want, src, sizeof want);
        for (int j = 0; j < 3; j++) {
            float dt = 16.0f / (36.6f - 20.3f);
            int top = src[j].y == 20.3f;
            want[j].y = top ? 20.0f : 37.0f;
            want[j].t = top ? (20.0f - 20.3f) * dt : 16.0f + (37.0f - 36.6f) * dt;
        }
        clamp_sprite_tri(want, &d);
        for (int j = 0; j < 3; j++)
            CHECK(dst[j].x == want[j].x && dst[j].y == want[j].y && dst[j].s == want[j].s
                  && fabsf(dst[j].t - want[j].t) < 1e-4f
                  && !memcmp(dst[j].uvb, want[j].uvb, sizeof dst[j].uvb)
                  && dst[j].round_uv == want[j].round_uv,
                  "vertex %d: result depends on the upload buffer's old contents", j);
        /* Nothing to snap or clamp: the upload buffer is not written. */
        sprite(orig, 10.0f, 20.0f, 26.0f, 36.0f, 0.0f, 0.0f, 16.0f, 16.0f, 1.0f);
        d.tex = 0xFFFF;
        memset(dst, 0xAB, sizeof dst);
        memcpy(keep, dst, sizeof keep);
        fix_sprite_tri(orig, dst, &d);
        CHECK(!memcmp(dst, keep, sizeof dst), "an aligned, unclamped sprite was rewritten");
        d.tex = 32;
    }

    puts("PASS: no 2x-8x reads outside the native footprint; interior mapping exact for widths 1-40;"
         " STQ units, mirroring, 1-row spans and selection");
    return 0;
}
'''
src = work / 'clamp.c'
src.write_text(source, encoding='utf-8')
exe = work / 'clamp.exe'
subprocess.run([str(prefix / 'bin/gcc.exe'), '-std=c23', '-O2', '-Wall', '-Wno-unused-function',
                '-I' + str(root / 'runtime/include'), str(src), '-lm', '-o', str(exe)],
               env=env, check=True)
subprocess.run([str(exe)], env=env, check=True)
subprocess.run([str(exe), 'off'], env=dict(env, PS2_SPRITE_CLAMP='0'), check=True)
