"""Adapt a Thru3D Lite export to the server RGB pipeline, then verify both eyes."""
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
    g = model.graph
    assert [i.name for i in g.input] == ["src", "r1i", "r2i", "r3i", "r4i"]
    assert [o.name for o in g.output] == ["pha", "pha_u8", "r1o", "r2o", "r3o", "r4o"]
    constant, normalize, stem = g.node[:3]
    assert constant.op_type == "Constant" and normalize.op_type == "Mul"
    assert np.isclose(numpy_helper.to_array(constant.attribute[0].t).item(), 1/255)
    assert list(normalize.input) == ["src", constant.output[0]]
    assert stem.op_type == "Conv" and stem.input[0] == normalize.output[0]
    kernel = next(i for i in g.initializer if i.name == stem.input[1])
    weights = numpy_helper.to_array(kernel)
    assert weights.shape[1] == 4 and not np.any(weights[:, 3])
    kernel.CopyFrom(numpy_helper.from_array(weights[:, :3].copy(), kernel.name))
    stem.input[0] = "src"  # server preprocessing already produces RGB in [0,1]
    del g.node[:2]
    del g.output[1]
    g.input[0].type.tensor_type.shape.dim[1].dim_value = 3
    for v in [*g.input, *g.output]:
        v.type.tensor_type.shape.dim[0].dim_param = "eyes"
    del g.value_info[:]
    onnx.checker.check_model(model)
    payload = model.SerializeToString()
    check(source, payload)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(payload)
    destination.with_suffix(".json").write_text(json.dumps({
        "sha256": hashlib.sha256(payload).hexdigest(),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "license": "GPL-3.0",
        "input": "RGB float32 0..1, 512x512 per eye",
        "state_channels": [1, 2, 1, 1]
    }, indent=2) + "\n", encoding="utf8")
    print(destination.name, hashlib.sha256(payload).hexdigest())


def check(source, payload):
    options = ort.SessionOptions()
    options.intra_op_num_threads = 3
    ref, adapted = (ort.InferenceSession(s, options, providers=["CPUExecutionProvider"])
                    for s in (str(source), payload))
    rng = np.random.default_rng(512)
    for batch in (1, 2):
        state = {f"r{i}i": np.zeros((batch, c, 512 >> i, 512 >> i), np.float32)
                 for i,c in enumerate((1,2,1,1),1)}
        original = [{k:v[j:j+1] for k,v in state.items()} for j in range(batch)]
        for _ in range(3):
            rgba = rng.uniform(0,255,(batch,4,512,512)).astype(np.float32)
            alpha, *rec = adapted.run(None, dict(src=rgba[:,:3]/255, **state))
            state = dict(zip(state, rec, strict=True))
            for j in range(batch):
                a, _, *r = ref.run(None, dict(src=rgba[j:j+1], **original[j]))
                original[j] = dict(zip(state, r, strict=True))
                np.testing.assert_allclose(a, alpha[j:j+1], atol=2e-4)
                for v, w in zip(r, rec, strict=True):
                    np.testing.assert_allclose(v, w[j:j+1], atol=1e-3)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    convert(args.source, args.destination)
