"""Export a fixed 1024x576 PC graph from the player's reviewed ZipDepth sources."""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import sys

import cv2
import numpy as np
import onnx
import onnxruntime as ort
import torch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("player", type=Path)
    parser.add_argument("video", type=Path, help="Local video for numerical verification")
    parser.add_argument("--out", type=Path, default=Path("build/zipdepth_pc"))
    args = parser.parse_args()
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(args.player / "tools/models"))
    from prepare_zipdepth_mnn import CHECKPOINT_SHA, REVISION, load_module, relative_error, sha
    from zipdepth_mobile import adapt

    src = args.player / "models/source/depth/zipdepth"
    checkpoint = src / "checkpoints/zipdepth_base.pth"
    metadata = json.loads((args.player / "models/manifest/zipdepth_video.json").read_text())
    arch = src / "zipdepth/model/architecture.py"
    utils = src / "zipdepth/utils/model_utils.py"
    if (sha(checkpoint) != CHECKPOINT_SHA or (src / "reviewed-commit.txt").read_text().strip() != REVISION
            or sha(arch) != metadata["architecture_sha256"] or sha(utils) != metadata["model_utils_sha256"]):
        raise ValueError("Unexpected ZipDepth source or checkpoint")
    torch.set_num_threads(4)
    model_utils = load_module("zipdepth_utils", utils)
    model = load_module("zipdepth_arch", arch).create_model(
        variant="base", global_mode="balanced", upsample_unfold=True).eval()
    state = torch.load(checkpoint, map_location="cpu", weights_only=True)
    model.load_state_dict(model_utils.strip_state_dict_prefixes(state.get("model_state_dict", state)))
    mobile = copy.deepcopy(model).fuse_for_inference()
    model_utils.fuse_remaining_conv_bn(mobile)
    mobile = adapt(mobile)
    width, height = 1024, 576
    cap = cv2.VideoCapture(str(args.video))
    samples = []
    try:
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        for idx in np.linspace(0, count - 1, 4, dtype=int):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(idx))
            ok, bgr = cap.read()
            if not ok:
                raise ValueError(f"Missing video frame {idx}")
            rgb = cv2.cvtColor(cv2.resize(bgr, (width, height), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
            samples.append((f"frame_{idx}", np.ascontiguousarray(rgb.transpose(2, 0, 1)[None], dtype=np.float32) / 255))
    finally:
        cap.release()
    samples.append(("seed42-noise", np.random.default_rng(42).random((1, 3, height, width), dtype=np.float32)))
    args.out.mkdir(parents=True, exist_ok=True)
    graph = args.out / "video_1024.onnx"
    validation = []
    with torch.inference_mode():
        torch.onnx.export(mobile, torch.from_numpy(samples[0][1]), str(graph), input_names=["src"],
                          output_names=["depth"], opset_version=17, dynamo=False)
        onnx.checker.check_model(str(graph))
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        session = ort.InferenceSession(str(graph), sess_options=options, providers=["CPUExecutionProvider"])
        for name, rgb in samples:
            original = model(torch.from_numpy(rgb)).numpy()
            expected = mobile(torch.from_numpy(rgb)).numpy()
            rewrite = relative_error(original, expected)
            error = relative_error(expected, session.run(None, {"src": rgb})[0])
            if error > 1e-4 or rewrite > 1e-2:
                raise ValueError(f"Graph validation failed for {name}: {rewrite=}, {error=}")
            validation.append(dict(input=name, rewrite_relative_max=rewrite, onnx_relative_max=error))
    manifest = {k: metadata[k] for k in ("model", "head", "license", "upstream", "revision", "checkpoint_sha256",
                                          "architecture_sha256", "model_utils_sha256")}
    with args.video.open("rb") as video_file:
        video_hash = hashlib.file_digest(video_file, "sha256").hexdigest()
    manifest.update(width=width, height=height, input="src float32 1x3x576x1024 RGB 0..1",
                    output="depth float32 1x1x576x1024 relative inverse depth (larger = nearer)",
                    frozen_onnx_sha256=sha(graph), validation_video_sha256=video_hash,
                    validation=validation)
    (args.out / "manifest_1024.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Verified {graph} on {len(validation)} inputs")


if __name__ == "__main__":
    main()
