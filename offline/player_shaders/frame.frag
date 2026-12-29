// VRPassthroughPlayer native/render-bridge/ease_fill_shaders.h (desktop GLSL)
uniform sampler2D source;
uniform sampler2D lifted;   // ease_across_fragment: N' left, N' right, near range around, the near itself (linear sampler)
uniform sampler2D highs;    // ease_reach_fragment: reach high left, reach high right (linear sampler)
uniform sampler2D near_map; // R8 pair mask (linear sampler); the left half is read
uniform sampler2D window;   // ease_window_fragment (linear sampler)
uniform ivec2 model;
uniform vec4 content;
uniform float tau;
uniform float bias;
uniform vec2 lifted_size;
uniform vec2 uv_scale;
uniform ivec2 size;         // eye width/height of the pair
uniform float shift;        // eye-width fraction between nearest and farthest
uniform float convergence;
uniform vec2 source_size;
out vec4 result;
vec2 rows;                  // the map row this texel lies in, and the next one toward the texel
float line;                 // the texel's own row
// The near map with real steps one column wide, as ease_lift_fragment: where the contour really is.
float crisp(float x) {
    vec2 m = vec2(model);
    vec2 q = clamp(content.xy + vec2(x, line) * content.zw, vec2(0.5) / m, vec2(1.0) - vec2(0.5) / m);
    float n = textureLod(near_map, vec2(q.x * 0.5, q.y), 0.0).r;
    vec4 w = textureLod(window, q, 0.0);
    float l = min(w.r, n), h = max(w.g, n);
    float g = clamp((h - l - tau) / tau, 0.0, 1.0);
    return n + (((n - l) >= bias * (h - l) ? h : l) - n) * g * g * (3.0 - 2.0 * g);
}
// The lifted map at x, on one map row. Rows are not blended: between two rows on either side of a contour
// the blend is a sheet of mixed picture lying down.
float map_row;
vec4 tap(float x) { return textureLod(lifted, vec2(x, map_row), 0.0); }
vec3 colour(float x) {
    vec2 edge = vec2(0.5) / source_size;
    return texture(source, clamp(vec2(x, line), edge, vec2(1.0) - edge) * uv_scale).rgb;
}
float px, tx, other, share, found_near, found_flag, found_fold;
// Where the texel shown at `shown` is read from, searching the map row map_row.
float find(vec2 shown, int view, float side, float k) {
    vec2 high = textureLod(highs, vec2(shown.x, map_row), 0.0).rg;
    float pa = shown.x - side * ((view == 0 ? high.r : high.g) - convergence) * k;
    vec2 p = vec2(pa, shown.y);
    found_near = -1.0; found_flag = 0.0; found_fold = 0.0;
    vec4 t = tap(pa); float n = view == 0 ? t.r : t.g;
    float q = shown.x - side * (n - convergence) * k;
    other = 0.0; share = 0.0;
    if (abs(q - pa) <= 3.0 * px && n - t.a < 0.008) {
        t = tap(q); n = view == 0 ? t.r : t.g;
        p.x = shown.x - side * (n - convergence) * k; found_near = t.a; found_flag = t.b;
    } else {
        float far = shown.x + side * convergence * k;
        float lo = pa, glo = (pa - q) * side, mlo = t.a, nlo = n, best = far, front = -1.0, flag = 0.0, blo = t.b;
        // pa itself may already be on a surface (a lifted one, which the short way above leaves to the walk)
        if (glo > -0.5 * px) {
            // only if a step from there stays there: pa may lie in the blend between two columns of a fold
            vec4 u = tap(q); float n2 = view == 0 ? u.r : u.g, q2 = shown.x - side * (n2 - convergence) * k;
            if (abs(q2 - q) <= px) { front = u.a; best = q2; flag = u.b; }
        }
        float j = side > 0.0 ? floor(pa / tx - 0.5) + 1.0 : ceil(pa / tx - 0.5) - 1.0;
        for (int i = 0; i < 64; ++i) {
            p.x = (j + side * float(i) + 0.5) * tx;
            bool last = (p.x - far) * side >= 0.0;
            if (last) p.x = far;
            if (convergence + (shown.x - p.x) * side / k <= front - 0.004) break;
            t = tap(p.x); n = view == 0 ? t.r : t.g;
            float g = (p.x + side * (n - convergence) * k - shown.x) * side;
            if ((nlo - n) * k > 1.5 * tx && mlo - t.a > 0.03) { // the near itself falls: a lift that ends between two columns is no fold
                // A fold: from one column to the next the map falls from a near thing to what is behind it.
                // Read as a slope, that column pair is a sheet of mixed picture pulled across the whole
                // parallax between them (streaks beside every slanted contour). It is a cut, and the cut
                // is where the near map itself falls between the two columns (halved three times), not
                // the middle of the pair, which would draw every contour in map-column stairs. Each side
                // holds its own lifted near up to the cut, and a crossing counts only on its own side.
                float a = lo, b = p.x, half_way = 0.5 * (mlo + t.a);
#ifdef PRECISE
                for (int s = 0; s < 3; ++s) { float c = 0.5 * (a + b); if (crisp(c) > half_way) a = c; else b = c; }
#endif
                float cut = 0.5 * (a + b);
                float pn = shown.x - side * (nlo - convergence) * k, pf = shown.x - side * (n - convergence) * k;
                // One texel across the cut the two pictures share the texel: half each at the cut itself.
                float in_near = (cut - pn) * side / px, in_far = (pf - cut) * side / px;
                if ((pn - lo) * side >= 0.0 && in_near >= 0.0 && mlo > front) {
                    front = mlo; best = pn; flag = blo; found_fold = 1.0; other = max(pf, cut); share = 0.5 * clamp(1.0 - in_near, 0.0, 1.0);
                } else if (in_far >= 0.0 && (p.x - pf) * side >= 0.0 && t.a > front) {
                    front = t.a; best = pf; flag = t.b; found_fold = 1.0; other = cut - side * 0.5 * px; share = 0.5 * clamp(1.0 + in_near, 0.0, 1.0) * step((pn - lo) * side, 1e9);
                }
            } else if (g >= 0.0 && glo < 0.0) {
                float f = clamp(-glo / max(g - glo, 1e-7), 0.0, 1.0), m = mix(mlo, t.a, f);
                if (m > front) { front = m; best = lo + (p.x - lo) * f; share = 0.0; flag = max(blo, t.b); found_fold = 0.0; }
            }
            lo = p.x; glo = g; mlo = t.a; nlo = n; blo = t.b;
            if (last) break;
        }
        p.x = best; found_near = front; found_flag = flag;
    }
    return p.x;
}
void main() {
    ivec2 o = ivec2(gl_FragCoord.xy);
    int view = o.x >= size.x ? 1 : 0;
    vec2 shown = vec2((float(o.x - view * size.x) + 0.5) / float(size.x), (float(o.y) + 0.5) / float(size.y));
    float side = view == 0 ? 1.0 : -1.0, k = shift * 0.5;
    // What is shown is the crossing whose own near (not its lifted near) is highest: a far texel lifted to
    // follow one near thing into its hole still stands behind any other near thing it meets there.
    // pa: where a surface as near as the highest lifted near in reach would be read; nothing is read from
    // beyond it. If what is there is nearly that near and not lifted, one fixed-point step settles it (a
    // move this small passes over nothing in front). Otherwise the map is walked from pa toward the far
    // end one map column at a time: between two columns the map is linear, so no crossing can be stepped
    // over, and inside a column pair the crossing is where the line meets it. The walk ends once the
    // line has dropped to the near of the best crossing found: nothing further along can be in front.
    px = 1.0 / float(size.x); tx = 1.0 / lifted_size.x;
    float row = shown.y * lifted_size.y - 0.5, base = floor(row + 0.5);
    rows = (vec2(base, base + (row > base ? 1.0 : -1.0)) + 0.5) / lifted_size.y;
    line = shown.y;
    map_row = rows.x;
    float x = find(shown, view, side, k);
#ifdef PRECISE
    // The second pass, drawn only on the texels the first marked (depth test): beside a fold, or beside
    // a contour along the rows. There the fold's cut is placed by the near map itself (in find), the
    // two pictures share the texel at the cut, and of the two map rows the one is taken whose near
    // agrees with the near map at the texel's own place, so no contour is drawn in map stairs.
    for (int turn = found_flag > 0.3 ? 1 : 0; turn > 0; --turn) { // the other row only beside a contour along the rows
        float c = crisp(x), near_a = found_near, share_a = share, other_a = other;
        map_row = rows.y;
        float xb = find(shown, view, side, k);
        if (abs(found_near - crisp(xb)) + 0.02 < abs(near_a - c)) x = xb; else { share = share_a; other = other_a; }
    }
    vec3 rgb = mix(colour(x), colour(other), share);
#else
    // The first pass, every texel: the map as it is (a fold cut at the middle of its column pair), and in
    // the depth buffer which texels the second pass must draw again. Doing the closer look here behind an
    // if costs every texel its price on this driver (measured: the pass twice as long, whatever the
    // condition); a depth test is a branch the hardware takes before the shader runs.
    gl_FragDepth = found_flag > 0.3 || found_fold > 0.5 ? 1.0 : 0.0;
    vec3 rgb = colour(x);
#endif
    result = vec4(rgb, 1.0);
}