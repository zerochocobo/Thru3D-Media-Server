// Windows ABI for the player's per-video depth state. All arrays are contiguous float32.
#include "depth_stabilizer.h"
#include "near_edge_fade.h"
#include "photo_depth.h"
#include "picture_bars.h"

struct VideoDepth {
    int width, height;
    quest::DepthStabilizer stabilizer;
    quest::PictureBars bars;
    VideoDepth(int w, int h) : width(w), height(h), stabilizer(w, h) { stabilizer.set_speed(1.5f); }
};

#define API extern "C" __declspec(dllexport)
API VideoDepth* depth_new(int w, int h) noexcept {
    try { return new VideoDepth(w, h); } catch (...) { return nullptr; }
}
API void depth_free(VideoDepth* state) { delete state; }
API int depth_input(VideoDepth* state, float* chw) noexcept {
    try {
        state->bars.apply(chw, state->width, state->height);
        return 0;
    } catch (...) { return -1; }
}
API int depth_analyze(VideoDepth* state, const float* rgb, int x, int y, int cw, int ch) noexcept {
    try {
        const auto& picture = state->bars.picture();
        int left = std::max(x, picture[0]), top = std::max(y, picture[1]);
        int right = std::min(x + cw, picture[0] + picture[2]);
        int bottom = std::min(y + ch, picture[1] + picture[3]);
        if (right > left && bottom > top)
            state->stabilizer.set_content(left, top, right-left, bottom-top);
        else state->stabilizer.set_content(x, y, cw, ch);
        state->stabilizer.analyze(rgb);
        return 0;
    } catch (...) { return -1; }
}
API int depth_process(VideoDepth* state, const float* inv, int step,
                      int x, int y, int cw, int ch, float shift, bool stretch, float* near) noexcept {
    try {
        state->stabilizer.finish(inv, step, near);
        for (int i = 0; i < state->width * state->height; ++i) {
            const float value = std::clamp(near[i], 0.f, 1.f) * 255.f;
            const int whole = static_cast<int>(value);
            near[i] = (whole + (value - whole >= .5f)) / 255.f;
        }
        quest::near_edge_fade(near, state->width, x, y, cw, ch, shift, 0.35f);
        if (stretch) quest::photo_limit_gradient(near, state->width, state->height, x, y, cw, ch, shift * cw * 0.5f);
        return state->stabilizer.last_cut() ? 1 : 0;
    } catch (...) { return -1; }
}
