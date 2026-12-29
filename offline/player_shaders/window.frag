// VRPassthroughPlayer native/render-bridge/ease_fill_shaders.h (desktop GLSL)
uniform sampler2D source;
uniform sampler2D near_map; // R8 pair mask; the left half is read
uniform vec2 uv_scale;
uniform ivec2 model;
uniform vec4 content;  // model = content.xy + eye_uv * content.zw
uniform int win;       // snap window, model columns
uniform int reach;     // parallax reach, model columns
uniform float eps;     // luma contrast across a model column at which a column counts half flat
out vec4 result;
float tap(int x, int y) { return texelFetch(near_map, ivec2(x, y), 0).r; }
float luma(vec2 uv) { return dot(texture(source, clamp(uv, vec2(0.0), vec2(1.0)) * uv_scale).rgb, vec3(0.299, 0.587, 0.114)); }
void main() {
    ivec2 a = ivec2(gl_FragCoord.xy);
    ivec2 lo = ivec2(ceil(content.xy * vec2(model) - 0.5));
    ivec2 hi = max(lo, ivec2(floor((content.xy + content.zw) * vec2(model) - 0.5)));
    int ay = clamp(a.y, lo.y, hi.y);
    float l = 2.0, h = -1.0, f = -1.0;
    for (int d = -win; d <= win; ++d) {
        float u = tap(clamp(a.x + d, lo.x, hi.x), ay);
        l = min(l, u); h = max(h, u);
    }
    // The reach high only says whether a step may be within a band's width of here (the lift pass skips
    // the texels where none is): every second column is enough, a near thing is wider than one column.
    f = h;
    for (int d = win + 1; d <= win + reach; d += 2)
        f = max(f, max(tap(clamp(a.x + d, lo.x, hi.x), ay), tap(clamp(a.x - d, lo.x, hi.x), ay)));
    // Flatness: the picture's horizontal contrast at the model's scale over three rows, so rows agree.
    vec2 uv = ((vec2(a) + 0.5) / vec2(model) - content.xy) / content.zw;
    vec2 d = vec2(0.5, 1.0) / (vec2(model) * content.zw);
    float e = 0.0;
    for (int j = -1; j <= 1; ++j)
        e += abs(luma(uv + vec2(d.x, float(j) * d.y)) - luma(uv + vec2(-d.x, float(j) * d.y)));
    result = vec4(l, h, f, eps / (e / 3.0 + eps));
}
