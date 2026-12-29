"""Convert the frozen FOOT6 T768 image backbone for per-eye realtime inference."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import onnx
import onnxruntime as ort
from onnx import numpy_helper


def convert(source: Path, destination: Path):
    model = onnx.load(source)
    graph = model.graph
    rgb, = graph.input
    alpha, = graph.output
    assert rgb.name == "rgb" and alpha.name == "alpha"
    for tensor, channels in ((rgb, 3), (alpha, 1)):
        dims = tensor.type.tensor_type.shape.dim
        assert [d.dim_value for d in dims] == [1, channels, 768, 768]
        dims[0].dim_param = "eyes"
    constant, normalize, stem = graph.node[:3]
    assert constant.op_type == "Constant" and normalize.op_type == "Div"
    assert numpy_helper.to_array(constant.attribute[0].t).item() == 255
    assert list(normalize.input) == [rgb.name, constant.output[0]]
    assert stem.op_type == "Conv" and stem.input[0] == normalize.output[0]
    # Both the stem and the edge branch use the normalized source.
    for node in graph.node[2:]:
        for index, name in enumerate(node.input):
            if name == normalize.output[0]:
                node.input[index] = rgb.name
    del graph.node[:2]
    del graph.value_info[:]
    onnx.checker.check_model(model)
    payload = model.SerializeToString()

    options = ort.SessionOptions()
    options.intra_op_num_threads = 3
    ref, adapted = (ort.InferenceSession(s, options, providers=["CPUExecutionProvider"])
                    for s in (str(source), payload))
    rng = np.random.default_rng(768)
    for batch in (1, 2):
        images = rng.uniform(0, 255, (batch, 3, 768, 768)).astype(np.float32)
        actual, = adapted.run(None, {"rgb": images / 255})
        for i in range(batch):
            expected, = ref.run(None, {"rgb": images[i:i+1]})
            np.testing.assert_allclose(actual[i:i+1], expected, atol=2e-4)
            print("batch", batch, "eye", i, "peak", np.max(np.abs(actual[i:i+1] - expected)))

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(payload)
    destination.with_suffix(".json").write_text(json.dumps({
        "sha256": hashlib.sha256(payload).hexdigest(),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "license": "GPL-3.0",
        "input": "RGB float32 0..1, 768x768 per eye",
        "model": "FOOT6 T768 single-frame backbone",
        "state_channels": []
    }, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    convert(args.source, args.destination)
