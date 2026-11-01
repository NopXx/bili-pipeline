"""Anime4K (v4) restore shaders running in PyTorch instead of mpv/libplacebo.

The CNN shaders are plain convolutions whose weights are written into the GLSL as
mat4 constants, so they are read straight out of the official .glsl files (no
retraining, no converted weight files): every "Conv" pass becomes a conv2d over
the textures it binds, with the shader's CReLU inputs (max(x,0), max(-x,0)).
Clamp_Highlights is reimplemented as written. Works on CUDA (Colab) or CPU.

Frames go in and out as 10-bit P010 (what NVDEC hands out and NVENC takes), and
the BT.709 limited-range YUV <-> RGB conversion is done on the GPU too, so the
CPU only moves bytes.
"""
import re

import torch
import torch.nn.functional as F


# ------------------------------------------------------------ GLSL parsing ---
def _floats(text):
    return [float(v) for v in text.split(",")]


def parse_cnn(glsl_text):
    """Return the conv passes of an Anime4K CNN shader, in order.

    Each pass: dict(save, inputs=[(texture, sign)], k=kernel size, weight, bias,
    residual). sign is +1 for max(x,0), -1 for max(-x,0), 0 for a raw texture.
    """
    passes = []
    for block in glsl_text.split("//!DESC")[1:]:
        if "Conv" not in block.splitlines()[0]:
            continue
        save = re.search(r"//!SAVE (\w+)", block).group(1)
        inputs = {}
        for name, body in re.findall(r"#define (go?_\d+)(?:\(x_off, y_off\))? (.*)", block):
            tex = re.search(r"(\w+?)_tex", body).group(1)
            sign = 0 if "max(" not in body else (-1 if "max(-(" in body else 1)
            inputs[int(name.split("_")[1])] = (tex, sign)
        order = [inputs[i] for i in sorted(inputs)]
        terms = re.findall(r"mat4\(([^)]*)\) \* (go?)_(\d+)(?:\(([-\d.]+), ([-\d.]+)\))?", block)
        k = 3 if terms[0][1] == "go" else 1
        weight = torch.zeros(4, 4 * len(order), k, k)
        for mat, _, idx, x, y in terms:
            a = _floats(mat)
            kx, ky = (int(float(x)) + 1, int(float(y)) + 1) if k == 3 else (0, 0)
            for j in range(4):          # input component (mat4 column, GLSL is column-major)
                for o in range(4):      # output component
                    weight[o, 4 * int(idx) + j, ky, kx] += a[4 * j + o]
        bias = torch.tensor(_floats(re.search(r"result \+= vec4\(([^)]*)\);", block).group(1)))
        passes.append(dict(save=save, inputs=order, k=k, weight=weight, bias=bias,
                           residual="+ MAIN_tex(MAIN_pos)" in block))
    if not passes:
        raise ValueError("no Anime4K Conv passes found in shader")
    return passes


# ------------------------------------------------------------------- model ---
LUMA = (0.299, 0.587, 0.114)


class Anime4KRestore(torch.nn.Module):
    """RGB (N,3,H,W) in [0,1] -> restored RGB, same size.

    glsl_text: an Anime4K_Restore_CNN_*.glsl. clamp_highlights reproduces
    Anime4K_Clamp_Highlights.glsl run around it (luma never brighter than the
    original's 5x5 neighbourhood max), as in the mpv presets. strength scales
    the change the shader makes: 0 keeps the source, 1 is Anime4K as written,
    above 1 sharpens further (out = source + strength * (anime4k - source)).

    Every intermediate texture is kept with a one-pixel replicated border
    (what the shaders' texOff edge clamping reads), so a layer's input is just
    its CReLU, with no separate padding copy, and convs use channels-last fp16.
    """

    def __init__(self, glsl_text, clamp_highlights=True, strength=1.0):
        super().__init__()
        # The shaders split each layer into 4-channel passes over the same
        # inputs (a GPU texture holds 4 channels); neighbouring passes with
        # identical inputs run here as one wider conv.
        self.stages = []
        for p in parse_cnn(glsl_text):
            last = self.stages[-1] if self.stages else None
            if last and not p["residual"] and not last["residual"] and last["inputs"] == p["inputs"] and last["k"] == p["k"]:
                last["saves"].append(p["save"])
                last["weight"] = torch.cat([last["weight"], p["weight"]])
                last["bias"] = torch.cat([last["bias"], p["bias"]])
            else:
                self.stages.append({**p, "saves": [p["save"]]})
        final = self.stages.pop()
        if not final["residual"]:
            raise ValueError("shader has no final residual pass")
        self.final_k = final["k"]
        self._plan_fast(final)
        # A layer whose inputs are max(y,0), max(-y,0) of one earlier layer's
        # whole output y builds them as relu(cat(y, -y)) in one go.
        self.crelu_of = {}
        for i, s in enumerate(self.stages):
            for j in range(i):
                saves = self.stages[j]["saves"]
                if s["inputs"] == [(name, 1) for name in saves] + [(name, -1) for name in saves]:
                    self.crelu_of[i] = j
        # The final 1x1 pass reads the CReLU of every earlier layer's output,
        # which is exactly what the following layer reads as input. So rather
        # than concatenating ~100 channels at the end, each layer adds its share
        # of the final sum from the input it already built (`taps`); chunks no
        # layer reads (the last layer's output) are left in `rest`.
        inputs, offset, self.taps, rest = (final["inputs"] if final["k"] == 1 else []), 0, {}, []
        while offset < len(inputs):
            match = next((i for i, s in enumerate(self.stages) if i not in self.taps
                          and inputs[offset:offset + len(s["inputs"])] == s["inputs"]), None)
            if match is None:
                rest.append(offset)
                offset += 1
            else:
                self.taps[match] = offset
                offset += len(self.stages[match]["inputs"])
        self.rest = [inputs[i] for i in rest]
        self.clamp_highlights = clamp_highlights
        self.strength = float(strength)
        cl = torch.channels_last
        for i, s in enumerate(self.stages):
            self.register_buffer(f"w{i}", s["weight"].contiguous(memory_format=cl))
            self.register_buffer(f"b{i}", s["bias"])
            if i in self.taps:
                start = 4 * self.taps[i]
                self.register_buffer(f"t{i}", final["weight"][:, start:start + 4 * len(s["inputs"])].contiguous(memory_format=cl))
        self.register_buffer("wrest", torch.cat([final["weight"][:, 4 * i:4 * i + 4] for i in rest], 1).contiguous(memory_format=cl)
                             if rest else torch.zeros(4, 0, 1, 1))
        self.register_buffer("bfinal", final["bias"])
        self.register_buffer("luma", torch.tensor(LUMA).view(1, 3, 1, 1))

    def _plan_fast(self, final):
        """The fast path, for shaders shaped like every Anime4K Restore CNN.

        There each layer reads either the raw image or max(y,0), max(-y,0) of
        one earlier layer's whole output y, and the final pass reads only such
        CReLU blocks. Then a layer can write [y, -y] directly (weights [W; -W])
        and relu it in place: the next layer's input, with no cat or neg, and
        the final pass becomes one small conv per block. Otherwise self.fast
        stays None and forward() takes the general route.
        """
        self.fast = None
        crelu = lambda saves: [(name, 1) for name in saves] + [(name, -1) for name in saves]
        sources = []
        for i, s in enumerate(self.stages):
            if s["inputs"] == [("MAIN", 0)]:
                sources.append(None)
                continue
            j = next((j for j in range(i) if s["inputs"] == crelu(self.stages[j]["saves"])), None)
            if j is None:
                return
            sources.append(j)
        chunks, offset = [], 0
        while offset < len(final["inputs"]):
            j = next((j for j, s in enumerate(self.stages)
                      if final["inputs"][offset:offset + 2 * len(s["saves"])] == crelu(s["saves"])), None)
            if j is None:
                return
            chunks.append((j, offset))
            offset += 2 * len(self.stages[j]["saves"])
        cl = torch.channels_last
        for i, s in enumerate(self.stages):
            self.register_buffer(f"fw{i}", torch.cat([s["weight"], -s["weight"]]).contiguous(memory_format=cl))
            self.register_buffer(f"fb{i}", torch.cat([s["bias"], -s["bias"]]))
        for n, (j, offset) in enumerate(chunks):
            width = 8 * len(self.stages[j]["saves"])
            self.register_buffer(f"fc{n}", final["weight"][:, 4 * offset:4 * offset + width].contiguous(memory_format=cl))
        self.fast = {"sources": sources, "chunks": [j for j, _ in chunks]}

    @staticmethod
    def _border(t):
        """Refill the one-pixel border from its neighbours (rows first, so corners follow)."""
        t[:, :, 0] = t[:, :, 1]
        t[:, :, -1] = t[:, :, -2]
        t[:, :, :, 0] = t[:, :, :, 1]
        t[:, :, :, -1] = t[:, :, :, -2]

    @staticmethod
    def _inputs(pairs, tex):
        return torch.cat([tex[name] if sign == 0 else F.relu(tex[name] if sign > 0 else -tex[name])
                          for name, sign in pairs], 1)

    def forward(self, rgb):
        n, _, h, w = rgb.shape
        main = torch.cat([rgb, torch.zeros(n, 1, h, w, dtype=rgb.dtype, device=rgb.device)], 1)
        main = F.pad(main, (1, 1, 1, 1), mode="replicate").contiguous(memory_format=torch.channels_last)
        if self.fast is not None:
            out = self._forward_fast(main, rgb)
        elif self.final_k == 1:
            out = self._forward_general(main, rgb)
        else:
            raise ValueError("unsupported shader layout")
        out = self._clamp(rgb, out)
        # The web preview blends the same two images in the browser, so this
        # must stay a plain linear blend applied after the clamp.
        return out if self.strength == 1.0 else rgb + self.strength * (out - rgb)

    def _forward_fast(self, main, rgb):
        crelu, acc = [], None
        for i, s in enumerate(self.stages):
            src = self.fast["sources"][i]
            x = main if src is None else crelu[src]
            z = F.conv2d(x, getattr(self, f"fw{i}"), getattr(self, f"fb{i}"), padding=s["k"] // 2)
            if s["k"] == 3:
                self._border(z)
            crelu.append(z.relu_())
        pad = self.final_k // 2
        for n, j in enumerate(self.fast["chunks"]):
            part = F.conv2d(crelu[j], getattr(self, f"fc{n}"), padding=pad)
            acc = part if acc is None else acc.add_(part)
        return acc[:, :3, 1:-1, 1:-1] + self.bfinal[:3].view(1, 3, 1, 1) + rgb

    def _forward_general(self, main, rgb):
        tex = {"MAIN": main}
        outputs, acc = {}, None
        for i, s in enumerate(self.stages):
            if i in self.crelu_of:
                y = outputs[self.crelu_of[i]]
                x = F.relu(torch.cat([y, -y], 1))
            else:
                x = self._inputs(s["inputs"], tex)
            # convs run on the bordered tensors; a 3x3 conv keeps the size
            # (its own zero-padded edge is then overwritten from the inside).
            y = F.conv2d(x, getattr(self, f"w{i}"), getattr(self, f"b{i}"), padding=s["k"] // 2)
            if s["k"] == 3:
                self._border(y)
            outputs[i] = y
            for k, name in enumerate(s["saves"]):
                tex[name] = y[:, 4 * k:4 * k + 4]
            if i in self.taps:
                part = F.conv2d(x, getattr(self, f"t{i}"))
                acc = part if acc is None else acc.add_(part)
        if self.rest:
            part = F.conv2d(self._inputs(self.rest, tex), self.wrest)
            acc = part if acc is None else acc.add_(part)
        return acc[:, :3, 1:-1, 1:-1] + self.bfinal[:3].view(1, 3, 1, 1) + rgb

    def _clamp(self, rgb, out):
        if self.clamp_highlights:
            luma_in = (rgb * self.luma.to(rgb.dtype)).sum(1, keepdim=True)
            stats = F.max_pool2d(F.pad(luma_in, (2, 2, 2, 2), mode="replicate"), 5, stride=1).clamp_min(0)
            luma_out = (out * self.luma.to(out.dtype)).sum(1, keepdim=True)
            out = out - (luma_out - torch.minimum(luma_out, stats))
        return out


# ------------------------------------------------------- P010 <-> RGB (709) ---
def p010_to_rgb(buf, w, h, device, dtype=torch.float16):
    """One P010 frame (bytes/ndarray, w*h*3 bytes) -> (1,3,h,w) RGB in [0,1].

    BT.709 limited range; chroma is left-sited horizontally and centred
    vertically (MPEG-2/H.26x default), upsampled bilinearly.
    """
    raw = torch.frombuffer(bytearray(buf), dtype=torch.int16).to(device, non_blocking=True)
    v = (raw.to(torch.int32) & 0xFFFF) >> 6
    y = v[: w * h].view(1, 1, h, w).to(dtype)
    uv = v[w * h:].view(h // 2, w // 2, 2).permute(2, 0, 1).unsqueeze(0).to(dtype)
    y = (y - 64) / 876
    uv = (uv - 512) / 896
    # vertical: chroma row j sits between luma rows 2j and 2j+1
    up = F.pad(uv, (0, 0, 1, 1), mode="replicate")
    even = 0.75 * up[:, :, 1:-1] + 0.25 * up[:, :, :-2]
    odd = 0.75 * up[:, :, 1:-1] + 0.25 * up[:, :, 2:]
    uv = torch.stack([even, odd], 3).flatten(2, 3)
    # horizontal: chroma column i sits on luma column 2i
    right = F.pad(uv, (0, 1, 0, 0), mode="replicate")[:, :, :, 1:]
    uv = torch.stack([uv, (uv + right) / 2], 4).flatten(3, 4)
    cb, cr = uv[:, :1], uv[:, 1:]
    r = y + 1.5748 * cr
    g = y - 0.18732427 * cb - 0.46812427 * cr
    b = y + 1.8556 * cb
    return torch.cat([r, g, b], 1)


def rgb_to_p010(rgb):
    """(1,3,h,w) RGB -> P010 bytes (BT.709 limited, chroma left-sited, centred)."""
    rgb = rgb.float().clamp(0, 1)
    r, g, b = rgb[:, 0:1], rgb[:, 1:2], rgb[:, 2:3]
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    cb = (b - y) / 1.8556
    cr = (r - y) / 1.5748
    uv = torch.cat([cb, cr], 1)
    uv = (uv[:, :, 0::2] + uv[:, :, 1::2]) / 2                       # vertical: average the pair
    pad = F.pad(uv, (1, 1, 0, 0), mode="replicate")
    uv = 0.25 * pad[:, :, :, 0:-2:2] + 0.5 * pad[:, :, :, 1:-1:2] + 0.25 * pad[:, :, :, 2::2]  # [1 2 1] at 2i
    yq = (y * 876 + 64).round().clamp(0, 1023)
    uvq = (uv * 896 + 512).round().clamp(0, 1023)
    out = torch.cat([yq.flatten(), uvq[0].permute(1, 2, 0).flatten()]).to(torch.int32) << 6
    return out.to(torch.int16).cpu().numpy().tobytes()
