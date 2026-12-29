"""NVDEC / NVENC offline player stereo conversion and shared RGB conversion kernels."""
from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import numpy as np

import config
from offline.player_stereo import PlayerStereo
from offline.two_dvr_audio import audio_input_args, has_audio
from offline.two_dvr_render import effective_eye_distance_mm
from utils.offline_outputs import discard_pending_output, pending_output_path, publish_pending_output
from utils.subprocess_hidden import hidden_subprocess_kwargs

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"


def _format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "--:--"
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return "--:--"
    if not np.isfinite(value):
        return "--:--"
    total = max(0, int(round(value)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _progress_message(done: int, total: int, started: float) -> str:
    elapsed = max(0.0, time.time() - started)
    fps = float(done) / max(1e-6, elapsed)
    if total > 0:
        percent = min(100.0, max(0.0, float(done) * 100.0 / float(total)))
        remaining = max(0, int(total) - int(done))
        eta = (float(remaining) / fps) if fps > 1e-6 and remaining > 0 else 0.0
        return (
            f"{done}/{total} frames ({percent:5.1f}%) "
            f"elapsed={_format_duration(elapsed)} eta={_format_duration(eta)} {fps:.1f} fps"
        )
    return f"{done} frames elapsed={_format_duration(elapsed)} eta=--:-- {fps:.1f} fps"


# BT.709 limited-range conversion (1080p+). Decode and encode use the same
# matrix so the RGB round-trip is consistent.
_NV12_RGB_KERNELS = r'''
extern "C" __global__ void nv12_to_rgb(
    const unsigned char* Y, const unsigned char* UV, unsigned char* rgb, int W, int H)
{
    int x = blockIdx.x*blockDim.x + threadIdx.x;
    int y = blockIdx.y*blockDim.y + threadIdx.y;
    if (x>=W || y>=H) return;
    float c = (float)Y[(long)y*W+x] - 16.0f;
    int cy=y>>1, cx=(x>>1)<<1;
    float du = (float)UV[(long)cy*W+cx]   - 128.0f;
    float dv = (float)UV[(long)cy*W+cx+1] - 128.0f;
    float R = 1.16438356f*c + 1.79274107f*dv;
    float G = 1.16438356f*c - 0.21324861f*du - 0.53290933f*dv;
    float B = 1.16438356f*c + 2.11240179f*du;
    long o=((long)y*W+x)*3;
    rgb[o+0]=(unsigned char)fminf(fmaxf(R,0.f),255.f);
    rgb[o+1]=(unsigned char)fminf(fmaxf(G,0.f),255.f);
    rgb[o+2]=(unsigned char)fminf(fmaxf(B,0.f),255.f);
}

// 10-bit P016/P010 (uint16 Y + interleaved uint16 UV) -> 8-bit RGB. The 10-bit
// sample sits in the high bits of the 16-bit container, so a right shift (8 for
// NVIDIA P016) brings it to 8-bit before the same BT.709 limited-range YUV->RGB
// used by nv12_to_rgb. Used for SDR 10-bit sources.
extern "C" __global__ void p016_to_rgb(
    const unsigned short* Y, const unsigned short* UV, unsigned char* rgb,
    int W, int H, int shift)
{
    int x = blockIdx.x*blockDim.x + threadIdx.x;
    int y = blockIdx.y*blockDim.y + threadIdx.y;
    if (x>=W || y>=H) return;
    float c = (float)((int)Y[(long)y*W+x] >> shift) - 16.0f;
    int cy=y>>1, cx=(x>>1)<<1;
    float du = (float)((int)UV[(long)cy*W+cx]   >> shift) - 128.0f;
    float dv = (float)((int)UV[(long)cy*W+cx+1] >> shift) - 128.0f;
    float R = 1.16438356f*c + 1.79274107f*dv;
    float G = 1.16438356f*c - 0.21324861f*du - 0.53290933f*dv;
    float B = 1.16438356f*c + 2.11240179f*du;
    long o=((long)y*W+x)*3;
    rgb[o+0]=(unsigned char)fminf(fmaxf(R,0.f),255.f);
    rgb[o+1]=(unsigned char)fminf(fmaxf(G,0.f),255.f);
    rgb[o+2]=(unsigned char)fminf(fmaxf(B,0.f),255.f);
}

// Pack tightly-spaced RGB8 into NV12.
extern "C" __global__ void rgb_to_nv12(
    const unsigned char* rgb, unsigned char* nv12, int W, int H)
{
    int x = blockIdx.x*blockDim.x + threadIdx.x;
    int y = blockIdx.y*blockDim.y + threadIdx.y;
    if (x>=W || y>=H) return;
    long i=((long)y*W+x)*3;
    float R=rgb[i], G=rgb[i+1], B=rgb[i+2];
    float Yv=16.f + 0.182586f*R + 0.614231f*G + 0.062007f*B;
    nv12[(long)y*W+x]=(unsigned char)fminf(fmaxf(Yv,0.f),255.f);
    if ((x&1)==0 && (y&1)==0){
        // average the 2x2 block for chroma
        float r=0,g=0,b=0; int n=0;
        for(int dy=0;dy<2;dy++)for(int dx=0;dx<2;dx++){
            int xx=min(x+dx,W-1), yy=min(y+dy,H-1); long j=((long)yy*W+xx)*3;
            r+=rgb[j]; g+=rgb[j+1]; b+=rgb[j+2]; n++;
        }
        r/=n; g/=n; b/=n;
        float U=128.f -0.100644f*r -0.338572f*g +0.439216f*b;
        float V=128.f +0.439216f*r -0.398942f*g -0.040274f*b;
        long uvbase=(long)W*H + (long)(y>>1)*W + (x);
        nv12[uvbase]  =(unsigned char)fminf(fmaxf(U,0.f),255.f);
        nv12[uvbase+1]=(unsigned char)fminf(fmaxf(V,0.f),255.f);
    }
}

// Pack RGBA (H,W,4) into NV12. RTX VSR returns RGBA8; taking [:,:,:3]
// produces a non-contiguous view whose pixel stride remains 4, so it must not
// be passed to the tightly-packed RGB kernel above.
extern "C" __global__ void rgba_to_nv12(
    const unsigned char* rgba, unsigned char* nv12, int W, int H)
{
    int x = blockIdx.x*blockDim.x + threadIdx.x;
    int y = blockIdx.y*blockDim.y + threadIdx.y;
    if (x>=W || y>=H) return;
    long i=((long)y*W+x)*4;
    float R=rgba[i], G=rgba[i+1], B=rgba[i+2];
    float Yv=16.f + 0.182586f*R + 0.614231f*G + 0.062007f*B;
    nv12[(long)y*W+x]=(unsigned char)fminf(fmaxf(Yv,0.f),255.f);
    if ((x&1)==0 && (y&1)==0){
        float r=0,g=0,b=0; int n=0;
        for(int dy=0;dy<2;dy++)for(int dx=0;dx<2;dx++){
            int xx=min(x+dx,W-1), yy=min(y+dy,H-1); long j=((long)yy*W+xx)*4;
            r+=rgba[j]; g+=rgba[j+1]; b+=rgba[j+2]; n++;
        }
        r/=n; g/=n; b/=n;
        float U=128.f -0.100644f*r -0.338572f*g +0.439216f*b;
        float V=128.f +0.439216f*r -0.398942f*g -0.040274f*b;
        long uvbase=(long)W*H + (long)(y>>1)*W + x;
        nv12[uvbase]=(unsigned char)fminf(fmaxf(U,0.f),255.f);
        nv12[uvbase+1]=(unsigned char)fminf(fmaxf(V,0.f),255.f);
    }
}
'''


def _encoder_kwargs(bitrate: str, fps: float) -> dict:
    kwargs = {"codec": "hevc", "bitrate": str(bitrate), "fps": f"{fps:.6f}",
              "gop": str(config.PASSTHROUGH_GOP),
              "bf": str(config.PASSTHROUGH_HEVC_BF),
              "repeatspspps": "1"}
    if config.PASSTHROUGH_PYNV_PRESET:
        kwargs["preset"] = str(config.PASSTHROUGH_PYNV_PRESET)
    if config.PASSTHROUGH_PYNV_RC:
        kwargs["rc"] = str(config.PASSTHROUGH_PYNV_RC)
    return kwargs


def _open_muxer(out: Path, fps: float, src: Path, start: float, duration: float, with_audio: bool):
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "warning", "-y", "-fflags", "+genpts",
           "-f", "hevc", "-framerate", f"{fps:.6f}", "-i", "-"]
    cmd += audio_input_args(src, start, duration, with_audio)
    cmd += ["-c:v", "copy", "-tag:v", "hvc1"]
    if str(config.PASSTHROUGH_HEVC_BF) == "0":
        # Raw HEVC has no container timestamps. As in the live MPEG-TS path,
        # round each absolute frame boundary, never a repeated frame period.
        # With B frames packet order need not equal presentation order.
        from utils.video_metadata import cfr_rate
        ticks = 90000 / cfr_rate(fps)
        step = f"{ticks.numerator}/{ticks.denominator}"
        pts = f"round(N*{step})"
        duration_expr = f"round((N+1)*{step})-{pts}"
        cmd += ["-bsf:v", f"setts=time_base=1/90000:ts={pts}:duration={duration_expr}",
                "-video_track_timescale", "90000"]
    cmd += ["-movflags", "+faststart", str(out)]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                            **hidden_subprocess_kwargs())


def convert_clip_pynv(src: Path, out: Path, engine, args,
                      start: float, duration: float, log=print) -> int:
    from offline.player_depth import trace_stage
    mark = time.perf_counter()
    import PyNvVideoCodec as nvc
    from pipeline.pynv_io import GpuNv12AppFrame, PyNvThreadedSerialDecoder, PyNvSimpleDecoder
    from pipeline.seek_effects import _RgbStage
    from utils.video_metadata import probe_video_metadata
    mark = trace_stage("codec-import", mark)

    try:
        _meta = probe_video_metadata(src)
        bit_depth = int(_meta.codec.bit_depth if _meta.codec and _meta.codec.bit_depth > 0 else 8)
    except Exception:
        bit_depth = 8
    sp = PyNvSimpleDecoder(src, bit_depth=bit_depth)
    info_obj = sp.info
    W, H, fps, total_frames = sp.info.width, sp.info.height, sp.info.fps, len(sp)
    sp.stop()
    start_frame = int(round(start * fps)) if start > 0 else 0
    n_frames = int(round(duration * fps)) if duration > 0 else (total_frames - start_frame)
    n_frames = max(0, min(n_frames, total_frames - start_frame))
    if not n_frames:
        log("no video frames in the requested interval")
        return 1
    with_audio = has_audio(src)
    mark = trace_stage("probe-and-decoder", mark)

    strength = effective_eye_distance_mm(args.eye_distance, args.strength) / 65
    renderer = PlayerStereo(W, H, engine, strength=strength, mode=args.hole_fill,
                            projection=args.projection, flat_fov=args.flat_fov, cuda=True)
    out_w, out_h = renderer.out_w, renderer.out_h
    rgb_stage = _RgbStage(W, H, output_width=out_w, output_height=out_h)
    mark = trace_stage("renderer", mark)
    out.parent.mkdir(parents=True, exist_ok=True)
    log(f"{src.name}: {W}x{H}@{fps:.3f} -> SBS {out_w}x{out_h} proj={args.projection} "
        f"fill={args.hole_fill} strength={strength:.2f} depth_stabilizer=scene_lock "
        f"model={args.model} depth={engine.providers[0]} pipeline=pynv")

    from utils.bitrate_estimator import parse_bitrate, projection_capped_bitrate
    eff_bitrate = projection_capped_bitrate(
        args.bitrate, src, args.projection,
        config.TWO_DVR_BITRATE_MULT_3D, config.TWO_DVR_BITRATE_MULT_VR,
    )
    if str(eff_bitrate) != str(parse_bitrate(args.bitrate)):
        log(f"{src.name}: bitrate capped {args.bitrate} -> {eff_bitrate/1e6:.1f}M "
            f"(<= {'4x' if str(args.projection).lower() in ('fisheye','hequirect') else '3x'} source)")
    enc = nvc.CreateEncoder(out_w, out_h, "NV12", False, **_encoder_kwargs(eff_bitrate, fps))
    pending = pending_output_path(out)
    mux = _open_muxer(pending, fps, src, start_frame / fps, n_frames / fps, with_audio)
    mark = trace_stage("encoder-and-mux-open", mark)

    started = time.time()
    count = 0
    dec = None
    completed = False
    try:
        dec = PyNvThreadedSerialDecoder(src, bit_depth=bit_depth, start_frame=start_frame, info=info_obj, num_frames=total_frames)
        for idx in range(start_frame, start_frame + n_frames):
            frame = dec.frame_at(idx).owned_copy()
            sbs = renderer.render(rgb_stage.rgb(frame))
            out_nv12 = rgb_stage.nv12(sbs, idx)
            flags = int(nvc.NV_ENC_PIC_FLAGS.FORCEIDR) | int(nvc.NV_ENC_PIC_FLAGS.OUTPUT_SPSPPS)
            app_frame = GpuNv12AppFrame(out_nv12, out_w, out_h)
            bitstream = enc.Encode(app_frame, flags) if count == 0 else enc.Encode(app_frame)
            if bitstream:
                mux.stdin.write(bitstream)
            count += 1
            if count == 1:
                mark = trace_stage("first-frame", mark)
            if count % 64 == 0:
                log(f"  {_progress_message(count, n_frames, started)}")
        mark = trace_stage("remaining-frames", mark)
        tail = enc.EndEncode()
        if tail:
            mux.stdin.write(tail)
        completed = True
    finally:
        renderer.close()
        if dec is not None:
            dec.stop()
        if mux.stdin:
            try:
                mux.stdin.close()
            except Exception:
                pass
        mux_err = (mux.stderr.read() or b"").decode("utf-8", "replace") if mux.stderr else ""
        mux.wait()
        if not completed:
            discard_pending_output(pending)
    trace_stage("flush-and-mux-close", mark)
    if mux.returncode not in (0, None):
        log(f"mux failed rc={mux.returncode}: {mux_err.strip()[:400]}")
        discard_pending_output(pending)
        return 1
    if count <= 0:
        discard_pending_output(pending)
        return 1
    if not publish_pending_output(pending, out):
        log(f"could not rename {pending.name} to {out.name}")
        discard_pending_output(pending)
        return 1
    elapsed = time.time() - started
    log(f"done {out.name}: {count} frames in {elapsed:.1f}s ({count / max(1e-6, elapsed):.1f} fps)")
    return 0
