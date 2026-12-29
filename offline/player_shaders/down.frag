// VRPassthroughPlayer native/render-bridge/ease_fill_shaders.h (desktop GLSL)
uniform sampler2D lifted;   // ease_lift_fragment: N' left, N' right, reach high, crisp near
uniform sampler2D window;
uniform vec4 content;
uniform vec2 out_size;
uniform float eye_h;
uniform float half_px;
uniform float pin;          // flatness under which a texel is a line of the picture
out vec4 result;
void main() {
    ivec2 o = ivec2(gl_FragCoord.xy);
    vec4 c = texelFetch(lifted, o, 0);
    vec2 best = c.rg - c.a;
    float wmax = half_px * (c.b - c.a), row = eye_h / out_size.y;
    bool line = texture(window, content.xy + gl_FragCoord.xy / out_size * content.zw).a < pin;
    if (wmax >= 1.0 && !line) {
        float g = 3.0 * row / half_px;
        int reach = min(12, int(ceil(wmax / (3.0 * row))));
        for (int i = 1; i <= reach; ++i) {
            vec4 a = texelFetch(lifted, ivec2(o.x, max(o.y - i, 0)), 0), b = texelFetch(lifted, ivec2(o.x, min(o.y + i, int(out_size.y) - 1)), 0);
            if (c.a <= a.a + 0.03) best = max(best, a.rg - a.a - float(i) * g);
            if (c.a <= b.a + 0.03) best = max(best, b.rg - b.a - float(i) * g);
        }
    }
    // rg: the texel's own lift (bands) and what came down the rows, apart: ba = own lifts; the near and
    // the line mark go in a second target-free way, the near in seven bits and the mark in the lowest.
    result = vec4(min(vec2(c.a) + best, vec2(c.b)), c.b, (floor(c.a * 127.0 + 0.5) * 2.0 + (line ? 1.0 : 0.0)) / 255.0);
}
