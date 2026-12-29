// VRPassthroughPlayer native/render-bridge/ease_fill_shaders.h (desktop GLSL)
uniform sampler2D near_map; // R8 pair mask (linear sampler); the left half is read
uniform sampler2D window;         // ease_window_fragment (linear sampler)
uniform ivec2 model;
uniform vec4 content;
uniform vec2 out_size;  // this pass's target
uniform float eye_w;    // eye width in px
uniform float half_px;  // half the maximum parallax in eye px
uniform float rho;      // band width over (hole + rim)
uniform float rim;      // far columns beside the contour that are dropped, px
uniform float tau;      // window range at which a step starts to count
uniform float bias;     // snap threshold inside the window: below 0.5 the near side grows
uniform float step0;    // near difference between neighbouring model columns that is a step
uniform float grow;     // px the near side grows
uniform float rise;     // px the near side grows up and down the rows only
out vec4 result;
// The near map with real steps one column wide; w: the window texel (low, high, reach high, flatness).
float crisp(vec2 uv, out vec4 w) {
    vec2 m = vec2(model);
    vec2 q = clamp(content.xy + uv * content.zw, vec2(0.5) / m, vec2(1.0) - vec2(0.5) / m);
    float n = texture(near_map, vec2(q.x * 0.5, q.y)).r;
    w = texture(window, q);
    float l = min(w.r, n), h = max(w.g, n);
    float g = clamp((h - l - tau) / tau, 0.0, 1.0);
    return n + (((n - l) >= bias * (h - l) ? h : l) - n) * g * g * (3.0 - 2.0 * g);
}
// How much nearer this far texel is drawn (near units) so that it follows the near side that begins
// within reach in direction dir. The hole of w px is taken up over a band of rho (w + rim) px, more
// where the picture is flat, fading to nothing at the band's far end.
float lift(vec2 uv, float nc, float flat0, float wmax, float dir) {
    float texel = 1.0 / (content.z * float(model.x)); // one model column in eye uv
    float tp = texel * eye_w;                          // and in eye px
    int steps = int(ceil((rim + rho * (wmax + rim)) / tp)) + 1;
    float prev = nc, top = nc, base = nc, a = 0.5 * flat0, b = 0.0, more = 0.0, flat1 = flat0, peak = nc; int k = 0, last = 0; bool found = false; vec4 w;
    for (int i = 1; i <= 48; ++i) {
        if (i > steps) break;
        float c = crisp(uv + vec2(dir * float(i) * texel, 0.0), w);
        // A step concerns this texel only while nothing from here to it (this texel included) is already
        // as near as halfway up it: the scan also passes steps of things beyond a gap this texel is in front of.
        if (found && i == last + 1 && c > prev + step0) { top = c; last = i; } // a soft edge still rising: one step, not two
        else if (c > prev + step0 && peak < prev + 0.5 * (c - prev)) {
            if (!found) { top = c; base = prev; k = i; found = true; last = i; }
            else {
                // A further step behind the first one (a person behind a fence picket): its hole is taken
                // up here too, by the plain eased profile, so what stands between follows as a piece.
                // Not through anything already as near as halfway up that step: the band ends there.
                float h2 = half_px * (c - prev), n2 = h2 + rim, b2 = rho * n2, s2 = ((float(i) - 0.5) * tp - rim) / b2;
                if (s2 < 1.0) more += n2 * (1.0 - s2) * (1.0 - s2);
            }
        }
        if (!found) { a += w.a; b += float(i) * w.a; flat1 = w.a; }
        peak = max(peak, c); prev = c;
    }
    more /= half_px;
    prev = base;
    if (!found) return more;
    float lo = float(k - 1), hi = float(k), mid = 0.5 * (prev + top);
    for (int i = 0; i < 3; ++i) {
        float t = 0.5 * (lo + hi);
        if (crisp(uv + vec2(dir * t * texel, 0.0), w) > mid) hi = t; else lo = t;
    }
    float u = 0.5 * (lo + hi) * tp;            // px from the contour
    float hole = half_px * (top - prev);
    float need = hole + rim, band = rho * need, far = rim + band;
    if (u >= far) return more;
    // never past the near side itself: a texel part way up a soft edge already stands nearer than the far level
    float room = max(top - nc, 0.0);
    if (u <= rim) return min((u + hole) / half_px, room) + more; // dropped columns fold onto the contour
    // weight (1 - s) * flatness, s = (v - rim) / band, integrated from the contour to here and on to the
    // band's end. Samples stand a model column apart; the ends are taken by their fraction of a column,
    // or the lift would step each time the texel crosses a column (stripes down the band).
    float cut = u / tp - (float(k) - 0.5);       // what the last sample before the contour covers beyond its own column
    a += cut * flat1; b += cut * float(k - 1) * flat1;
    float here = a * (1.0 - (u - rim) / band) + b * tp / band;
    float rest = 0.5 * (1.0 - (u - rim) / band) * flat0;
    for (int i = 1; i <= 48; ++i) {
        float v = u + float(i) * tp, part = clamp((far - v) / tp + 0.5, 0.0, 1.0);
        if (part <= 0.0) break;
        vec2 m = vec2(model);
        vec2 q = clamp(content.xy + (uv - vec2(dir * float(i) * texel, 0.0)) * content.zw, vec2(0.5) / m, vec2(1.0) - vec2(0.5) / m);
        rest += part * clamp(1.0 - (v - rim) / band, 0.0, 1.0) * texture(window, q).a;
    }
    return min(need * rest / max(here + rest, 1e-4) / half_px, room) + more;
}
void main() {
    vec2 uv = gl_FragCoord.xy / out_size;
    vec4 w, e; float nc = crisp(uv, w);
    float wmax = half_px * (w.b - nc), l = 0.0, r = 0.0;
    // The near side grown by `grow` px (iw3's edge dilation): the cut falls on the far side's picture, and
    // the teeth a snapped contour has from one model row to the next are closed.
    vec2 g = vec2(grow / eye_w, grow / eye_w * out_size.x / out_size.y);
    float grown = nc;
    if (grow > 0.0) grown = max(max(crisp(uv + vec2(g.x, 0.0), e), crisp(uv - vec2(g.x, 0.0), e)), max(crisp(uv + vec2(0.0, g.y), e), crisp(uv - vec2(0.0, g.y), e)));
    // Up and down only: the model's contour along the rows (the top of a head) lies a row or two inside the
    // thing and falls over as many rows, and a row has no hole to show where it is. The rows of the thing
    // left outside would move with what is behind it: the top of the head cut off and drawn beside it.
    // Grown over them, the thing is whole and a strip of what is behind moves with it instead.
    if (rise > 0.0) {
        float gy = rise / eye_w * out_size.x / out_size.y;
        for (int i = 1; i <= 3; ++i) grown = max(grown, max(crisp(uv + vec2(0.0, gy * float(i) / 3.0), e), crisp(uv - vec2(0.0, gy * float(i) / 3.0), e)));
    }
    if (wmax >= max(1.0, half_px * step0)) { l = lift(uv, nc, w.a, wmax, 1.0); r = lift(uv, nc, w.a, wmax, -1.0); }
    // the lift belongs to the texel's own near; a texel the near side has grown over stands at the near side's
    result = vec4(min(max(grown, nc + l), 1.0), min(max(grown, nc + r), 1.0), max(w.b, max(nc, grown)), max(nc, grown));
}
