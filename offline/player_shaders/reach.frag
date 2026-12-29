// VRPassthroughPlayer native/render-bridge/ease_fill_shaders.h (desktop GLSL)
uniform sampler2D lifted;   // ease_across_fragment (or ease_lift_fragment)
uniform vec2 out_size;
uniform ivec2 reach;        // this map's columns toward the near end, toward the far end (left eye: left, right)
out vec4 result;
void main() {
    ivec2 o = ivec2(gl_FragCoord.xy);
    vec4 c = texelFetch(lifted, o, 0);
    vec2 high = c.rg;
    int top = int(out_size.x) - 1;
    for (int i = 1; i <= reach.x; ++i) {
        high.x = max(high.x, texelFetch(lifted, ivec2(max(o.x - i, 0), o.y), 0).r);
        high.y = max(high.y, texelFetch(lifted, ivec2(min(o.x + i, top), o.y), 0).g);
    }
    for (int i = 1; i <= reach.y; ++i) {
        high.x = max(high.x, texelFetch(lifted, ivec2(min(o.x + i, top), o.y), 0).r);
        high.y = max(high.y, texelFetch(lifted, ivec2(max(o.x - i, 0), o.y), 0).g);
    }
    result = vec4(high, 0.0, 1.0);
}
