"use strict";
// 第二版 mechanical.js 的模型变换、WebGL 三角面与软件深度缓冲。
// 位姿以工程基线为准，预览不改变工程，也不作碰撞验收。
function createAssembly(canvas, $) {
  const mm = 0.0254,
    deg = Math.PI / 180;
  let yaw = -22,
    pitch = 53,
    ox = 0,
    oy = 0,
    zoom = 1,
    redrawId = 0,
    pan = null;
  const gl = canvas.getContext("webgl", { antialias: true, alpha: true });
  const cpu = gl ? null : canvas.getContext("2d");
  let vertices, colors, factor, centre, program, buffer, material;
  function queueDraw() {
    if (!redrawId)
      redrawId = requestAnimationFrame(() => {
        redrawId = 0;
        if (!canvas.hidden) draw();
      });
  }
  function fit() {
    yaw = -22;
    pitch = 53;
    ox = oy = 0;
    zoom = 1;
    queueDraw();
  }
  function scale(k) {
    zoom = Math.min(14, Math.max(0.25, zoom * k));
    queueDraw();
  }
  canvas.oncontextmenu = (e) => e.preventDefault();
  canvas.onpointerdown = (e) => {
    canvas.setPointerCapture(e.pointerId);
    pan = { x: e.clientX, y: e.clientY, yaw, pitch, ox, oy, shift: e.shiftKey || e.button !== 0 };
  };
  canvas.onpointermove = (e) => {
    if (!pan) return;
    const x = e.clientX - pan.x,
      y = e.clientY - pan.y;
    if (pan.shift) {
      ox = pan.ox + x;
      oy = pan.oy + y;
    } else {
      yaw = pan.yaw + x * 0.45;
      pitch = Math.min(90, Math.max(-90, pan.pitch + y * 0.4));
    }
    queueDraw();
  };
  canvas.onlostpointercapture = () => {
    pan = null;
  };

  canvas.onwheel = (e) => {
    e.preventDefault();
    scale(Math.exp(-e.deltaY * 0.0014));
  };
  new ResizeObserver(queueDraw).observe(canvas);
  function turn(x, y, q) {
    if (!Number.isInteger(q)) {
      const a = (q * Math.PI) / 2,
        c = Math.cos(a),
        s = Math.sin(a);
      return [c * x - s * y, s * x + c * y];
    }
    switch (q) {
      case 1:
        return [-y, x];
      case 2:
        return [-x, -y];
      case 3:
        return [y, -x];
      default:
        return [x, y];
    }
  }
  function pose(p, x, y) {
    const [u, v] = turn(x - p.ox, (y - p.oy) * (p.flip ? -1 : 1), p.q);
    return [p.cx + u, p.cy + v];
  }
  function pose3(p, x, y, z, depth) {
    return [...pose(p, x, y), p.flip ? -depth - z : z];
  }

  function refreshMesh(scene, view, parts, ids, markers) {
    const [l, b, r, t] = view.bbox.map((v) => v * mm);
    const depth = scene.thickness;
    const picked = new Set(ids),
      marked = new Set(markers);
    const pts = [],
      rgb = [];
    const amber = 0xff853b,
      teal = 0x49f5de;

    const tri = (a, v, c, color) => {
      const x = v[0] - a[0],
        y = v[1] - a[1],
        z = v[2] - a[2],
        i = c[0] - a[0],
        j = c[1] - a[1],
        k = c[2] - a[2];
      const nx = y * k - z * j,
        ny = z * i - x * k,
        nz = x * j - y * i;
      const mag = Math.hypot(nx, ny, nz);
      if (mag < 1e-10) return;
      const shade = 0.48 + 0.53 * Math.abs((-0.32 * nx - 0.46 * ny + 0.83 * nz) / mag);
      const R = ((color >> 16) * 0.93 + 12) * shade,
        G = (((color >> 8) & 255) * 0.93 + 12) * shade,
        B = ((color & 255) * 0.93 + 12) * shade;
      pts.push(...a, ...v, ...c);
      rgb.push(R, G, B, R, G, B, R, G, B);
    };
    function quad(a, b, c, d, color) {
      tri(a, b, c, color);
      tri(a, c, d, color);
    }
    function plane(x, y, r, t, z, color) {
      quad([x, y, z], [r, y, z], [r, t, z], [x, t, z], color);
    }
    function pad(q, z, w, h, angle, color, rect = false) {
      const sn = Math.sin(angle * deg),
        cs = Math.cos(angle * deg);
      const at = (u, v) => [q.x + u * cs - v * sn, q.y + u * sn + v * cs, z];
      const a = w / 2,
        b = h / 2;
      if (rect) {
        quad(at(-a, -b), at(a, -b), at(a, b), at(-a, b), color);
        return;
      }
      const centre = at(0, 0);
      let prev = at(a, 0);
      for (let i = 1; i <= 24; i++) {
        const u = Math.cos((i * Math.PI) / 12),
          v = Math.sin((i * Math.PI) / 12);
        const p = at(u * a, v * b);
        tri(centre, prev, p, color);
        prev = p;
      }
    }

    const green = 0x146c60;
    const ring = [];
    if (view.radius && view.outline.length === 4) {
      const rad = view.radius * mm;
      [
        [r - rad, t - rad],
        [l + rad, t - rad],
        [l + rad, b + rad],
        [r - rad, b + rad],
      ].forEach(([x, y], i) => {
        for (let k = 0; k <= 12; k++) {
          const a = ((i + k / 12) * Math.PI) / 2;
          ring.push([x + rad * Math.cos(a), y + rad * Math.sin(a)]);
        }
      });
    } else for (const [x, y] of view.outline) ring.push([x * mm, y * mm]);
    // 非凸板外形显示边界与侧壁，避免错误填充凹口。
    const cross = (a, p, q) => (p[0] - a[0]) * (q[1] - a[1]) - (p[1] - a[1]) * (q[0] - a[0]);
    const turns = ring.map((p, i) => cross(p, ring[(i + 1) % ring.length], ring[(i + 2) % ring.length]));
    const convex = !turns.some((v) => v < -1e-8) || !turns.some((v) => v > 1e-8);
    ring.forEach((p, i) => {
      const q = ring[(i + 1) % ring.length];
      if (convex)
        for (const z of [0, -depth]) tri([...ring[0], z], [...p, z], [...q, z], z ? 0x15503f : green);
      quad([...p, 0], [...q, 0], [...q, -depth], [...p, -depth], 0xb0a575);
    });
    let high = 0,
      low = 0;
    for (const p of parts) {
      const flip = p.side !== p.base.side;
      const q = ((((p.angle + (flip ? p.base.angle : -p.base.angle)) % 360) + 360) % 360) / 90;
      const part = { cx: p.x * mm, cy: p.y * mm, ox: p.base.x * mm, oy: p.base.y * mm, q, flip };
      const color = marked.has(p.id) ? amber : picked.has(p.id) ? teal : null;
      const mesh = scene.meshes[p.id];
      const top = p.side === "Top";
      if (mesh) {
        const { xyz, faces } = mesh;
        const v = [];
        for (let i = 0; i < xyz.length; i += 3) {
          const vertex = pose3(part, xyz[i], xyz[i + 1], xyz[i + 2], depth);
          high = Math.max(high, vertex[2]);
          low = Math.min(low, vertex[2]);
          v.push(vertex);
        }
        for (let i = 0; i < faces.length; i += 4)
          tri(v[faces[i]], v[faces[i + 1]], v[faces[i + 2]], color ?? faces[i + 3]);
      } else plane(...p.body.map((x) => x * mm), top ? 0.006 : -depth - 0.006, color ?? 0x8694ad);
      for (const a of p.pads)
        for (const upper of a.through ? [true, false] : [top]) {
          const z = upper ? 0.012 : -depth - 0.012;
          pad(
            { x: a.point[0] * mm, y: a.point[1] * mm },
            z,
            a.w * mm,
            a.h * mm,
            a.angle,
            0xe5b46c,
            a.shape === "RECT",
          );
        }
    }
    vertices = new Float32Array(pts);
    colors = new Uint8ClampedArray(rgb);
    centre = [(l + r) / 2, (b + t) / 2, (high + low) / 2];
    factor = Math.max(1, Math.hypot(r - l, t - b, high - low));
    if (gl) upload();
    queueDraw();
    return convex;
  }
  function upload() {
    if (!program) {
      program = gl.createProgram();
      const shader = (kind, source) => {
        const sh = gl.createShader(kind);
        gl.shaderSource(sh, source);
        gl.compileShader(sh);
        if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) throw Error("无法编译三维显示着色器");
        gl.attachShader(program, sh);
      };
      shader(
        gl.VERTEX_SHADER,
        "attribute vec3 point,col;uniform mat3 camera;uniform vec3 origin,offset;varying vec3 rgb;void main(){gl_Position=vec4(camera*(point-origin)+offset,1.0);rgb=col;}",
      );
      shader(
        gl.FRAGMENT_SHADER,
        "precision mediump float;varying vec3 rgb;void main(){gl_FragColor=vec4(rgb,1.0);}",
      );
      gl.linkProgram(program);
      gl.useProgram(program);
      buffer = gl.createBuffer();
      material = gl.createBuffer();
    }
    for (const [key, obj, data] of [
      ["point", buffer, vertices],
      ["col", material, colors],
    ]) {
      gl.bindBuffer(gl.ARRAY_BUFFER, obj);
      gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW);
      const index = gl.getAttribLocation(program, key);
      gl.enableVertexAttribArray(index);
      gl.vertexAttribPointer(index, 3, key === "col" ? gl.UNSIGNED_BYTE : gl.FLOAT, key === "col", 0, 0);
    }
  }
  function draw() {
    if (!vertices) return;
    const ratio = Math.min(window.devicePixelRatio || 1, gl ? 2 : 1.25);
    const w = Math.round(canvas.clientWidth * ratio),
      h = Math.round(canvas.clientHeight * ratio);
    if (!w || !h) return;
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
    const k = (zoom * 1.14 * Math.min(w, h)) / factor;
    $("zoom").textContent = Math.round(zoom * 100) + "%";
    const c = Math.cos(yaw * deg),
      s = Math.sin(yaw * deg),
      u = Math.sin(pitch * deg),
      v = Math.cos(pitch * deg);
    const xx = [c, -s, 0],
      yy = [s * u, c * u, v],
      zz = [s * v, c * v, -u];
    if (gl) {
      gl.viewport(0, 0, w, h);
      gl.clearColor(0, 0, 0, 0);
      gl.enable(gl.DEPTH_TEST);
      gl.clear(gl.DEPTH_BUFFER_BIT | gl.COLOR_BUFFER_BIT);
      const loc = (n) => gl.getUniformLocation(program, n);
      gl.uniformMatrix3fv(
        loc("camera"),
        false,
        [0, 1, 2].flatMap((i) => [(xx[i] * 2 * k) / w, (yy[i] * 2 * k) / h, zz[i] / (2 * factor)]),
      );
      gl.uniform3fv(loc("origin"), centre);
      gl.uniform3f(loc("offset"), (2 * ox * ratio) / w, (-2 * oy * ratio) / h, 0);
      gl.drawArrays(gl.TRIANGLES, 0, vertices.length / 3);
    } else {
      raster(w, h, xx, yy, zz, k, ox * ratio, oy * ratio);
    }
  }
  // 禁用硬件加速时仍按每像素深度显示原始三角面。
  function raster(w, h, xx, yy, zz, k, mx, my) {
    const pix = cpu.createImageData(w, h),
      zbuf = new Float32Array(w * h).fill(Infinity);
    const v = new Float32Array(vertices.length);
    for (let i = 0; i < v.length; i += 3) {
      const x = vertices[i] - centre[0],
        y = vertices[i + 1] - centre[1],
        z = vertices[i + 2] - centre[2];
      v[i] = (x * xx[0] + y * xx[1]) * k + w / 2 + mx;
      v[i + 1] = -(x * yy[0] + y * yy[1] + z * yy[2]) * k + h / 2 + my;
      v[i + 2] = x * zz[0] + y * zz[1] + z * zz[2];
    }
    for (let i = 0; i < v.length; i += 9) {
      const a = v[i],
        b = v[i + 1],
        d = v[i + 3] - a,
        e = v[i + 4] - b,
        f = v[i + 6] - a,
        g = v[i + 7] - b,
        area = d * g - e * f;
      if (Math.abs(area) < 1e-8) continue;
      const l = Math.max(0, Math.ceil(a + Math.min(0, d, f))),
        r = Math.min(w - 1, a + Math.max(0, d, f));
      const t = Math.max(0, Math.ceil(b + Math.min(0, e, g))),
        s = Math.min(h - 1, b + Math.max(0, e, g));
      for (let y = t; y <= s; y++)
        for (let x = l; x <= r; x++) {
          const m = ((x - a) * g - (y - b) * f) / area,
            n = ((y - b) * d - (x - a) * e) / area;
          if (m < 0 || n < 0 || m + n > 1) continue;
          const z = v[i + 2] * (1 - m - n) + v[i + 5] * m + v[i + 8] * n,
            index = y * w + x;
          if (z >= zbuf[index]) continue;
          zbuf[index] = z;
          const p = index * 4;
          pix.data[p] = colors[i];
          pix.data[p + 1] = colors[i + 1];
          pix.data[p + 2] = colors[i + 2];
          pix.data[p + 3] = 255;
        }
    }
    cpu.putImageData(pix, 0, 0);
  }

  return { refreshMesh, fit, scale };
}
