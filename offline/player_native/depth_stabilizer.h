#pragma once

#include <algorithm>
#include <cstdint>
#include <vector>

namespace quest {

/** 2D->3D near map from the depth model's relative inverse depth, ported from PTMediaServer's
 * realtime path (offline/two_dvr_gpu.py _GpuNearPreprocessor + two_dvr_render.py
 * TemporalDepthStabilizer, utils/scene_detection.py):
 *  1. scene cut (HSV hue/saturation histogram, Bhattacharyya; or, beyond PTMediaServer, a large
 *     motion-compensated gray residual with some colour change) resets all state;
 *  2. 5/95 percentile band, smoothed across frames (rebase on a whole-band jump, preserving
 *     temporal history within the same RGB shot);
 *  3. VVPS stabilizer: only the low-frequency base (box, min(h,w)/16) is smoothed in time and
 *     the current frame's detail is always re-added; the previous base is first moved by the
 *     global shift (phase correlation) and blended per tile by the motion-compensated gray
 *     residual (evidence gate), after a bounded affine match;
 *  4. foreground dilated by round(w/512) px (soft_shift hole fill).
 * Beyond PTMediaServer, the scene is the unit of depth (set_still_hold, on by default). Inside a
 * shot the model's answer for a picture that does not change wanders within a second or two, in
 * scale and in which part it takes for nearer; filtering frame to frame follows it. Instead:
 *  - the shot's first frame sets its scale; every later frame is brought to the shot's map by a
 *    scale and offset fitted where the picture has not changed, not stretched to its own band,
 *    so what moves is measured with the same ruler as what stays;
 *  - where the picture holds still, judged against the picture the held depth belongs to so that
 *    a fade lets go, the base follows at kSceneHold instead of 0.15;
 *  - a cut ends the scene and all of this starts over.
 * Also: a frame whose model output is flat (a black frame: every value the same)
 * has no depth in it. Inside a shot it repeats the previous map and keeps all history, instead of
 * showing one flat frame and starting over (a 20 px whole-picture flash on Foundation S01E02).
 * Pure C++ (no Android): host-testable. Not thread-safe.
 *
 * The PC path runs once per frame; here the model may skip frames. Every per-frame rate is
 * applied as 1 - (1 - a)^k for k source frames since the previous call, so time constants match. */
class DepthStabilizer {
public:
    DepthStabilizer(int width, int height);
    void reset();
    /** inv: model output (larger = nearer), w*h. rgb: the model input, float CHW in [0, 1].
     * frame_step: source frames since the previous call (>= 1). near: output w*h in [0, 1]. */
    void process(const float* inv, const float* rgb, int frame_step, float* near);
    // Analyze the same RGB input concurrently with model inference. Only
    // finish() commits a frame to the temporal history.
    void analyze(const float* rgb);
    void finish(const float* inv, int frame_step, float* near);
    bool last_cut() const { return last_cut_; }
    float last_dx() const { return last_dx_; }
    float last_dy() const { return last_dy_; }
    float last_response() const { return last_response_; }
    uint64_t cuts() const { return cuts_; }
    /** Diagnostics of the last call: motion residual (0-255), colour distance, the shot's residual level. */
    float last_residual() const { return mc_residual_; }
    float last_distance() const { return hist_distance_; }
    float residual_level() const { return residual_level_; }
    struct Timing { double scene_ms = 0, band_ms = 0, box_ms = 0, motion_ms = 0, blend_ms = 0, stabilize_ms = 0, dilation_ms = 0; };
    const Timing& last_timing() const { return timing_; }
    /** Foreground dilation radius in model pixels; negative restores the default round(w/512), >= 1. */
    void set_dilation(int radius) { dilation_ = radius; }
    /** Temporal smoothing speed: per-frame rates of the depth base and of the near band are multiplied
     * by speed (1 = PTMediaServer defaults, 2 = settles twice as fast, at most rate 1). */
    void set_speed(float speed) { speed_ = speed > 0 ? speed : 1.f; }
    /** Scene lock, on by default: the rate at which the base follows a new frame where the picture
     * holds still (0 turns the scene lock and the scene anchor off: the frame-to-frame filter of
     * before, 0.15 at speed 1.5, each frame stretched to its own band). See the class comment. */
    void set_still_hold(float rate) { still_hold_ = rate > 0 ? std::min(rate, 1.f) : 0.f; }
    /** Frames that repeated the previous map because the model's output was flat. */
    uint64_t flat_frames() const { return flat_frames_; }
    /** Frames whose scale and offset were fitted to the scene's map (scene anchor). */
    uint64_t anchor_fits() const { return anchor_fits_; }
    /** Pixels of the picture inside a letterboxed model input; only they set the near band
     * (empty or invalid: the whole map). */
    void set_content(int x, int y, int width, int height) {
        const bool valid = width > 0 && height > 0 && x >= 0 && y >= 0 && x + width <= w_ && y + height <= h_;
        cx_ = valid ? x : 0; cy_ = valid ? y : 0; cw_ = valid ? width : w_; ch_ = valid ? height : h_;
    }

    // Scene lock. Foundation S01E02 4:58-14:00, 12,996 frames, 4K px of disparity at strength 50%:
    // still 24 px tiles travelled 5.01 px within 2 s (worst 5% 16.7, 40% of them above 4 px) with the
    // frame-to-frame filter, and 2.07 / 1.73 / 1.53 px at 0.02 / 0.01 / 0.005 with the scene anchor
    // (at 0.01, with kCutMinResidual: 1.48, worst 5% 4.9, 8% above 4 px). The step between what moves
    // and the still picture beside it differs from the model's by 0.74 px before and 0.77 / 0.82 / 0.85
    // after. Depth edges are 13% lower (2.62 -> 2.27 px per model pixel): frames are no longer stretched
    // to their own band (research/video_depth_replay/hold_eval.py, general_eval.py).
    static constexpr float kSceneHold = 0.01f;
    // Scene anchor: the model must agree this well with the scene's map where the picture holds
    // still, and its scale stay within this factor of the band's, to be fitted; else the scene's last
    // scale is used. The scale returns to the band's at kAnchorRecentre per frame.
    static constexpr float kAnchorCorrelation = 0.5f, kAnchorScaleRange = 2.5f, kAnchorRecentre = 0.01f;
    // A band narrower than this share of the shot's band is a failed frame, not a flat scene.
    static constexpr float kFlatBand = 0.02f;
    // Parameters (PTMediaServer defaults).
    static constexpr float kNormAlpha = 0.10f, kNormReset = 1.0f;
    static constexpr float kDepthAlpha = 0.20f, kEvidenceLock = 0.5f;
    static constexpr float kAffineMaxScale = 0.20f, kAffineMaxBias = 0.12f;
    static constexpr float kMcMinResponse = 0.05f, kMcMaxShift = 96.0f;
    static constexpr float kEvidLo = 6.0f, kEvidHi = 36.0f;
    static constexpr float kCutThreshold = 0.4f, kCutRefEma = 0.95f;
    static constexpr int kCutCooldown = 24;
    // Second cut signal (not in PTMediaServer): a shot change inside one grade keeps its colours
    // (distance 0.10-0.14, as ordinary motion) but not its picture. Mean gray residual after the
    // global shift, 0-255 on the small grid: portrait_cuts cuts 10.7-11.8, its other frames <= 5.9.
    // Quiet for kCutResidualHold source frames after any cut: right after a cut in an HDR10 action
    // montage, fast motion and grain flicker repeated it 2-9 frames later.
    static constexpr float kCutResidual = 8.5f, kCutResidualDistance = 0.08f;
    static constexpr int kCutResidualHold = 12;
    // The residual must also jump above the shot's own recent level (an EMA of its residual), or rise
    // less while the colours jump too: rippling water, grain or a handheld camera hold it at 20-28 for
    // seconds, and Foundation S01E02 (4:58-14:00) then re-cut every hold, 13-14 frames, resetting the
    // map each time (156 of its 301 cuts were inside a shot). portrait_cuts' 10.7-11.8 stand on <= 5.9.
    static constexpr float kCutResidualRise = 1.8f, kCutResidualLevelRate = 0.2f;
    static constexpr float kCutResidualRiseWithJump = 1.25f, kCutResidualJump = 0.10f;
    // A colour cut (distance > kCutThreshold) must also jump by kCutJump against the previous call
    // or change the picture (residual > kCutResidual). Same film: its real cuts jumped by a median
    // 0.36 with residual < 8.5 in 3%; fire and slowly lit sets drifted past 0.4 at +0.03-0.07 with
    // residual 3-7, against a reference that trails them.
    static constexpr float kCutJump = 0.12f;
    // No cut without a change of picture. Same film: its 148 real cuts change the gray by 6.6 or more
    // (mean absolute, 0-255); 7 of 26 verdicts off them sat in shots at luma 4-18 that changed by 0.7-3.4.
    static constexpr float kCutMinResidual = 3.0f;

    // Exposed for tests: phase correlation of two equally sized float images (Hann windowed).
    // Returns the shift (dx, dy) that registers a onto b, b(x) ~ a(x - d); response in [0, 1].
    static void phase_correlate(const std::vector<float>& a, const std::vector<float>& b, int w, int h,
                                float* dx, float* dy, float* response);

private:
    int w_, h_, sw_, sh_;
    bool have_band_ = false, initialized_ = false, have_small_ = false;
    float speed_ = 1.f, still_hold_ = kSceneHold;
    bool flat_ = false;
    bool anchored_ = false, have_scale_ = false; // scene anchor: this frame was fitted; the scene has a scale
    float scale_s_ = 1.f, scale_b_ = 0.f; // the scale and offset last fitted in this scene
    uint64_t flat_frames_ = 0, anchor_fits_ = 0;
    int cx_ = 0, cy_ = 0, cw_ = 0, ch_ = 0; // content rectangle (cw_ 0: the whole map)
    float lo_ = 0, hi_ = 1;
    std::vector<float> near_, base_cur_, base_prev_, base_warp_, tmp_, alpha_;
    std::vector<float> gray_;
    std::vector<float> small_cur_, small_prev_, resid_small_;
    std::vector<float> ref_small_; // still hold: gray the held base belongs to
    std::vector<float> last_near_; // previous output, repeated by a flat frame
    std::vector<float> held_;      // scene anchor: the scene's map so far (before dilation)
    // Scene cut detector.
    std::vector<float> ref_hist_, hist_;
    float hist_distance_ = 0, previous_distance_ = 0;
    bool have_ref_ = false;
    int cooldown_left_ = 0;
    int dilation_ = -1;
    bool last_cut_ = false;
    int since_cut_ = 1 << 20; // source frames since the last cut
    // Motion of this frame against the previous model input (small grid), shared by the cut test and the stabilizer.
    bool mc_valid_ = false;
    float mc_dx_ = 0, mc_dy_ = 0, mc_residual_ = 0;
    float residual_level_ = 0; // EMA of this shot's motion residual (0: none yet)
    float last_dx_ = 0, last_dy_ = 0, last_response_ = 0;
    uint64_t cuts_ = 0;
    Timing timing_;

    void histogram(const float* rgb);
    bool scene_cut(int frame_step);
    void follow_reference(int frame_step);
    void motion(const float* rgb);
    void band(const float* inv, int frame_step);
    bool anchor(const float* inv, int frame_step);
    void stabilize(int frame_step);
};

} // namespace quest
