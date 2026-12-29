"""Desktop OpenGL execution of the player's layered fill passes (ease_pair)."""
from math import ceil
from pathlib import Path

import moderngl
import numpy as np

SHADERS = Path(__file__).with_name("player_shaders")
_VERTEX = """#version 330
void main() {
    vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""


class LayeredFill:
    def __init__(self, width, height, model_size, shift):
        self.ctx = moderngl.create_standalone_context(require=330)
        self.programs = {}
        self.textures = {}
        self.targets = {}
        self.eye = width, height
        self.model = mw, mh = model_size
        self.lift_size = lw, lh = max(2, width // 3), max(2, height // 3)
        half = shift * 0.5 * width
        self.common = dict(model=model_size, content=(0., 0., 1., 1.), uv_scale=(1., 1.),
                           out_size=(lw, lh), eye_w=width, eye_h=height, half_px=half,
                           tau=.035, bias=.5, source_size=self.eye, size=self.eye,
                           lifted_size=(lw, lh), shift=shift, convergence=.35)
        columns = mw / width
        self.window = dict(win=max(1, ceil(8 * columns)), reach=ceil((1 + 2*(half+1)) * columns)+1, eps=.022)
        self.lift = dict(rho=2., rim=1., step0=.03, grow=0., rise=1.2 * height / mh)
        self.reach = dict(reach=(ceil(half*.65*lw/width)+2, ceil(half*.35*lw/width)+2))
        for name, size, components in [
            ("source", self.eye, 3), ("near_map", (2*mw, mh), 1), ("window", model_size, 4),
            *((n, self.lift_size, 4) for n in ("lift", "down", "across", "reach")),
            ("frame", (width*2, height), 3),
        ]:
            texture = self.ctx.texture(size, components)
            texture.repeat_x = texture.repeat_y = False
            self.textures[name] = texture
            if name not in ("source", "near_map"):
                depth = self.ctx.depth_renderbuffer(size) if name == "frame" else None
                self.targets[name] = self.ctx.framebuffer([texture], depth_attachment=depth)
                shader = (SHADERS / (name + ".frag")).read_text(encoding="utf-8")
                self._program(name, shader)
                if name == "frame":
                    self._program("precise", "#define PRECISE\n" + shader)

    def _program(self, name, shader):
        program = self.ctx.program(vertex_shader=_VERTEX, fragment_shader="#version 330\n" + shader)
        self.programs[name] = program, self.ctx.vertex_array(program, [])

    def _draw(self, target, inputs, uniforms=None, program_name=None):
        program, vao = self.programs[program_name or target]
        self.targets[target].use()
        for unit, (sampler, texture) in enumerate(inputs.items()):
            if sampler in program:
                self.textures[texture].use(unit)
                program[sampler].value = unit
        for key, value in (self.common | (uniforms or {})).items():
            if key in program:
                program[key].value = value
        vao.render(vertices=3)

    def render(self, frame, near):
        self.textures["source"].write(frame, alignment=1)
        self.textures["near_map"].write(np.tile(near, (1, 2)), alignment=1)
        self._draw("window", {"source": "source", "near_map": "near_map"}, self.window)
        self._draw("lift", {"near_map": "near_map", "window": "window"}, self.lift)
        self._draw("down", {"lifted": "lift", "window": "window"}, {"pin": .35})
        self._draw("across", {"lifted": "down", "bands": "lift"})
        self._draw("reach", {"lifted": "across"}, self.reach)
        inputs = {"source": "source", "lifted": "across", "highs": "reach",
                  "near_map": "near_map", "window": "window"}
        # Mark folded/ambiguous pixels in the depth attachment, then refine only those pixels.
        frame_target = self.targets["frame"]
        self.ctx.enable(moderngl.DEPTH_TEST)
        try:
            frame_target.depth_mask = True
            self.ctx.depth_func = "1"
            self._draw("frame", inputs)
            frame_target.depth_mask = False
            self.ctx.depth_func = "<"
            self._draw("frame", inputs, program_name="precise")
        finally:
            frame_target.depth_mask = True
            self.ctx.disable(moderngl.DEPTH_TEST)
        w, h = self.eye
        return np.frombuffer(self.targets["frame"].read(components=3, alignment=1), np.uint8).reshape(h, 2*w, 3)

    def close(self):
        self.ctx.release()
