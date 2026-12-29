// VRPassthroughPlayer native/render-bridge/ease_fill_shaders.h (desktop GLSL)
uniform sampler2D lifted;   // ease_down_fragment
uniform sampler2D bands;    // ease_lift_fragment
uniform vec2 out_size;
uniform float eye_w;
uniform float half_px;
out vec4 result;
void main() {
    ivec2 o = ivec2(gl_FragCoord.xy);
    vec4 c = texelFetch(lifted, o, 0);
    vec4 own = texelFetch(bands, o, 0);            // before the fade down the rows
    float code = floor(c.a * 255.0 + 0.5), nc = floor(code * 0.5) / 127.0;
    bool line = mod(code, 2.0) > 0.5;
    vec2 best = c.rg - nc, band = max(own.rg - own.a, vec2(0.0));
    float wmax = half_px * (c.b - nc), column = eye_w / out_size.x;
    if (wmax >= 1.0 && !line) {
        float h = 0.5 * column / half_px, hs = 4.0 * column / half_px; // squeeze to half, stretch to five times
        int reach = min(32, int(ceil(wmax / (0.5 * column))));
        float dl = 1e3, dr = 1e3;                    // columns to the nearest line of the picture, left and right
        for (int i = 1; i <= reach; ++i) {
            vec4 a = texelFetch(lifted, ivec2(max(o.x - i, 0), o.y), 0), b = texelFetch(lifted, ivec2(min(o.x + i, int(out_size.x) - 1), o.y), 0);
            float ca = floor(a.a * 255.0 + 0.5), cb = floor(b.a * 255.0 + 0.5), na = floor(ca * 0.5) / 127.0, nb = floor(cb * 0.5) / 127.0;
            if (mod(ca, 2.0) > 0.5) dl = min(dl, float(i));
            if (mod(cb, 2.0) > 0.5) dr = min(dr, float(i));
            if (abs(nc - na) <= 0.06) best.x = max(best.x, a.r - na - float(i) * h); // left eye: the far side moves right
            if (abs(nc - nb) <= 0.06) best.y = max(best.y, b.g - nb - float(i) * h);
        }
        // Beside a line the fade rises from nothing: squeezed toward the line it moves at, stretched from the
        // one it leaves, both bounded, so a line keeps its place and its width. A band's own lift is kept.
        best.x = max(band.x, min(best.x, min(h * dr, hs * dl)));
        best.y = max(band.y, min(best.y, min(h * dl, hs * dr)));
    } else if (line) best = band;
    // b: how far the near differs from the texels above and below (times four): the frame pass chooses
    // between two map rows only where they differ. A contour across the rows is its own matter there.
    float low = nc, top = nc;
    for (int dy = -1; dy <= 1; dy += 2) {
        float v = floor(floor(texelFetch(lifted, ivec2(o.x, clamp(o.y + dy, 0, int(out_size.y) - 1)), 0).a * 255.0 + 0.5) * 0.5) / 127.0;
        low = min(low, v); top = max(top, v);
    }
    result = vec4(min(vec2(nc) + best, vec2(c.b)), min((top - low) * 4.0, 1.0), nc);
}
