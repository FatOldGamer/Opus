"""Instanced assembly viewport for the Windows Opus workbench."""

from array import array
from collections import defaultdict
import ctypes as ct
from ctypes import wintypes as win
from dataclasses import dataclass
from math import ceil, cos, isfinite, pi, sin, sqrt
import sys
from time import perf_counter_ns
import tkinter as tk

from phase1.view import Mesh


IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
BACKGROUND = '#142233'
STRIDE = 20


@dataclass(frozen=True, slots=True)
class VisualDefinition:
    id: str
    bounds: tuple[float, float, float, float, float, float]
    mesh: Mesh | None = None
    kind: str = 'block'


@dataclass(frozen=True, slots=True)
class VisualInstance:
    id: str
    definition_id: str
    translation: tuple[float, float, float] = (0.0, 0.0, 0.0)
    rotation: tuple[float, ...] = IDENTITY
    visibility: bool = True


def _rotation(values):
    if values == IDENTITY:
        return IDENTITY
    if len(values) == 9:
        if not all(isfinite(value) for value in values):
            raise ValueError('Een rotatiematrix moet eindig zijn')
        return values
    if len(values) != 4:
        raise ValueError('Geef een 3×3-rotatiematrix of quaternion x/y/z/w')
    norm = sqrt(sum(value * value for value in values))
    if not isfinite(norm) or norm == 0:
        raise ValueError('Een quaternion moet eindig en niet nul zijn')
    x, y, z, w = (value / norm for value in values)
    return (1 - 2 * (y*y + z*z), 2 * (x*y - z*w), 2 * (x*z + y*w),
            2 * (x*y + z*w), 1 - 2 * (x*x + z*z), 2 * (y*z - x*w),
            2 * (x*z - y*w), 2 * (y*z + x*w), 1 - 2 * (x*x + y*y))


def _dot(first, second):
    return sum(a * b for a, b in zip(first, second, strict=True))


def _local_box(definition):
    low, high = definition.bounds[:3], definition.bounds[3:]
    if len(high) != 3 or not all(isfinite(value) for value in definition.bounds):
        raise ValueError(f'Ongeldige weergavegrenzen voor {definition.id}')
    if any(a > b for a, b in zip(low, high, strict=True)):
        raise ValueError(f'Omgekeerde weergavegrenzen voor {definition.id}')
    center = tuple((a + b) / 2 for a, b in zip(low, high, strict=True))
    size = tuple(max(b - a, 1e-6) for a, b in zip(low, high, strict=True))
    return center, size


def _frame_box(instances, boxes):
    low, high = [float('inf')] * 3, [float('-inf')] * 3
    for instance in instances:
        if not instance.visibility:
            continue
        center, size = boxes[instance.definition_id]
        rotation = _rotation(instance.rotation)
        if rotation == IDENTITY:
            for axis, offset in enumerate(instance.translation):
                middle, extent = offset + center[axis], size[axis] / 2
                low[axis] = min(low[axis], middle - extent)
                high[axis] = max(high[axis], middle + extent)
            continue
        for axis in range(3):
            column = rotation[axis*3:axis*3+3]
            middle = instance.translation[axis] + _dot(column, center)
            extent = sum(abs(value) * length for value, length in zip(column, size, strict=True)) / 2
            low[axis] = min(low[axis], middle - extent)
            high[axis] = max(high[axis], middle + extent)
    if low[0] == float('inf'):
        return (0.0, 0.0, 0.0), 1.0
    center = tuple((a + b) / 2 for a, b in zip(low, high, strict=True))
    radius = sqrt(sum((b - a)**2 for a, b in zip(low, high, strict=True))) / 2
    return center, max(radius, 1e-6)


def _camera(yaw, pitch):
    x, y, sine, cosine = cos(yaw), sin(yaw), sin(pitch), cos(pitch)
    return (-y, x, 0.0), (-x*sine, -y*sine, cosine), (x*cosine, y*cosine, sine)


def _cube():
    mesh = array('f')
    for axis in range(3):
        horizontal, vertical = (axis+1) % 3, (axis+2) % 3
        for facing in (-1, 1):
            normal = tuple(facing if index == axis else 0 for index in range(3))
            vertices = []
            for x, y in ((-.5, -.5), (.5, -.5), (.5, .5), (-.5, .5)):
                point = [0.0] * 3
                point[axis], point[horizontal], point[vertical] = facing/2, x, y
                vertices.append(point)
            indices = (0, 1, 2, 0, 2, 3) if facing > 0 else (0, 2, 1, 0, 3, 2)
            for index in indices:
                mesh.extend((*vertices[index], *normal))
    return mesh


def _cylinder(sides=12):
    mesh = array('f')
    for side in range(sides):
        first, second = 2*pi*side/sides, 2*pi*(side+1)/sides
        ax, ay, bx, by = cos(first)/2, sin(first)/2, cos(second)/2, sin(second)/2
        nx, ny = cos((first+second)/2), sin((first+second)/2)
        for position in ((ax, ay, -.5), (bx, by, -.5), (bx, by, .5),
                         (ax, ay, -.5), (bx, by, .5), (ax, ay, .5)):
            mesh.extend((*position, nx, ny, 0))
        for z, cap in ((-.5, ((0, 0), (bx, by), (ax, ay))),
                       (.5, ((0, 0), (ax, ay), (bx, by)))):
            for x, y in cap:
                mesh.extend((x, y, z, 0, 0, z*2))
    return mesh


def _asset(mesh):
    vertices = array('f')
    for triangle in mesh.triangles:
        for index in triangle.nodes:
            vertices.extend((*mesh.points[index], *triangle.normal))
    return vertices


def _record(instance, definition, box, origin, index):
    offset = tuple(a - b for a, b in zip(instance.translation, origin, strict=True))
    if not all(isfinite(value) for value in offset):
        raise ValueError(f'Ongeldige positie voor {instance.id}')
    center, size = box
    style = 1 if definition.mesh is not None else 0
    return array('f', (*offset, *center, *size, *_rotation(instance.rotation),
                       index if instance.visibility else 0, style))


_VERTEX = '''#version 330 core
layout(location=0) in vec3 vertex;
layout(location=1) in vec3 normal;
layout(location=2) in vec3 offset;
layout(location=3) in vec3 center;
layout(location=4) in vec3 size;
layout(location=5) in vec3 row0;
layout(location=6) in vec3 row1;
layout(location=7) in vec3 row2;
layout(location=8) in vec2 meta;
uniform vec3 u_right, u_up, u_front;
uniform vec3 u_map;
uniform vec2 u_pan;
uniform float u_pixels;
uniform int u_mode;
flat out int instance_id;
out float shade;
vec3 rotate(vec3 v) {return vec3(dot(row0,v), dot(row1,v), dot(row2,v));}
vec3 project(vec3 v) {return vec3(dot(v,u_right),dot(v,u_up),-dot(v,u_front))*u_map;}
void main() {
    instance_id = int(meta.x + 0.5);
    float radius = length(size) * 0.5;
    float pixels = radius * u_pixels;
    vec3 clip = project(offset + rotate(center));
    clip.xy += u_pan;
    bool detail = meta.y > 0.5 && pixels >= 6.0;
    bool point_lod = pixels < 1.65;
    bool rejected = instance_id == 0 || any(greaterThan(abs(clip.xy),vec2(1) + radius*u_map.xy));
    rejected = rejected || (u_mode == 0 && (detail || point_lod));
    rejected = rejected || (u_mode == 1 && !detail);
    rejected = rejected || (u_mode == 2 && !point_lod);
    if (rejected) {gl_Position = vec4(4,4,4,1); gl_PointSize=1.0; shade=0.0; return;}
    if (u_mode == 2) {
        gl_Position = vec4(clip,1.0);
        gl_PointSize = clamp(2.0*pixels,1.0,3.3);
        shade = 0.83;
    } else {
        vec3 position = u_mode == 1 ? vertex : center + vertex*size;
        gl_Position = vec4(project(offset + rotate(position)),1.0);
        gl_Position.xy += u_pan;
        vec3 n = normalize(rotate(normal));
        shade = 0.55 + 0.45 * max(dot(n,normalize(u_front*0.8 + u_up*0.6)),0.0);
    }
}
'''

_FRAGMENT = '''#version 330 core
flat in int instance_id;
in float shade;
uniform int u_picking, u_selected;
out vec4 color;
void main() {
    if (u_picking != 0) {
        color = vec4(vec3(instance_id & 255, (instance_id >> 8) & 255, (instance_id >> 16) & 255)/255.0,1);
    } else {
        vec3 base = instance_id == u_selected ? vec3(1,.64,.30) : vec3(.49,.68,.82);
        color = vec4(shade*base,1);
    }
}
'''


class _PixelFormat(ct.Structure):
    _fields_ = [('size', win.WORD), ('version', win.WORD), ('flags', win.DWORD)] + [
        (name, ct.c_ubyte) for name in (
            'type', 'color', 'red', 'red_shift', 'green', 'green_shift', 'blue', 'blue_shift',
            'alpha', 'alpha_shift', 'accum', 'accum_red', 'accum_green', 'accum_blue',
            'accum_alpha', 'depth', 'stencil', 'auxiliary', 'layer', 'reserved',
        )
    ] + [('layer_mask', win.DWORD), ('visible_mask', win.DWORD), ('damage_mask', win.DWORD)]


def _api(dll, name, result, *parameters):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = parameters
    return function


@dataclass(slots=True)
class _Batch:
    vao: int
    vertex_buffer: int
    instance_buffer: int
    vertices: int
    count: int
    mode: int
    bytes: int


class _OpenGL:
    """WGL context and retained native instance buffers owned by the Tk thread."""

    def __init__(self, window):
        if sys.platform != 'win32':
            raise RuntimeError('WGL is alleen beschikbaar op Windows')
        self.window = window
        self.context = None
        self.batches = []
        self.slots = defaultdict(list)
        user = ct.WinDLL('user32', use_last_error=True)
        gdi = ct.WinDLL('gdi32', use_last_error=True)
        self.library = ct.WinDLL('opengl32', use_last_error=True)
        self.release = _api(user, 'ReleaseDC', ct.c_int, win.HWND, win.HDC)
        self.delete = _api(self.library, 'wglDeleteContext', win.BOOL, win.HANDLE)
        self.activate = _api(self.library, 'wglMakeCurrent', win.BOOL, win.HDC, win.HANDLE)
        self.swap = _api(gdi, 'SwapBuffers', win.BOOL, win.HDC)
        self.get_proc = _api(self.library, 'wglGetProcAddress', ct.c_void_p, ct.c_char_p)
        self.dc = _api(user, 'GetDC', win.HDC, win.HWND)(window)
        if not self.dc:
            raise RuntimeError('Windows gaf geen OpenGL-venstercontext')
        try:
            self._configure(gdi)
        except Exception:
            self.close()
            raise

    def _configure(self, gdi):
        get = _api(gdi, 'GetPixelFormat', ct.c_int, win.HDC)
        choose = _api(gdi, 'ChoosePixelFormat', ct.c_int, win.HDC, ct.POINTER(_PixelFormat))
        install = _api(gdi, 'SetPixelFormat', win.BOOL, win.HDC, ct.c_int, ct.POINTER(_PixelFormat))
        describe = _api(gdi, 'DescribePixelFormat', ct.c_int, win.HDC, ct.c_int, win.UINT, ct.POINTER(_PixelFormat))
        requested = _PixelFormat(size=ct.sizeof(_PixelFormat), version=1, flags=0x25, color=24, depth=24)
        chosen = get(self.dc)
        if not chosen:
            chosen = choose(self.dc, ct.byref(requested))
            if not chosen or not install(self.dc, chosen, ct.byref(requested)):
                raise RuntimeError('Geen dubbelgebufferd WGL-pixelformaat')
        actual = _PixelFormat()
        if not describe(self.dc, chosen, ct.sizeof(actual), ct.byref(actual)):
            raise RuntimeError('WGL kon het pixelformaat niet vaststellen')
        if not actual.flags & 1 or not actual.depth:
            raise RuntimeError('De WGL-context heeft geen depth- of swapbuffer')
        create = _api(self.library, 'wglCreateContext', win.HANDLE, win.HDC)
        self.context = create(self.dc)
        if not self.context or not self.activate(self.dc, self.context):
            raise RuntimeError('WGL-context kon niet worden geactiveerd')

        get_string = self.function('glGetString', ct.c_char_p, ct.c_uint)
        vendor, renderer, version = ((get_string(code) or b'').decode(errors='replace')
                                     for code in (0x1F00, 0x1F01, 0x1F02))
        number = version.split(' ', 1)[0].split('.')
        if len(number) < 2 or tuple(map(int, number[:2])) < (3, 3):
            raise RuntimeError(f'OpenGL 3.3 vereist, gevonden {version} ({renderer})')
        software = bool(actual.flags & 0x40) or any(word in renderer.lower() for word in (
            'software', 'llvmpipe', 'swiftshader', 'gdi generic', 'warp', 'basic render',
        ))
        self.info = {'backend': 'WGL / OpenGL instancing', 'vendor': vendor,
                     'renderer': renderer, 'version': version, 'hardware': not software}
        self._load_functions()
        self.program = self._program()
        self.use(self.program)
        self.uniform = {name: self.location(self.program, f'u_{name}'.encode()) for name in (
            'right', 'up', 'front', 'map', 'pan', 'pixels', 'mode', 'picking', 'selected',
        )}
        self.enable(0x0B71)  # GL_DEPTH_TEST
        self.enable(0x8642)  # GL_PROGRAM_POINT_SIZE
        self.disable(0x0BD0)  # GL_DITHER, required for exact colour IDs

    def function(self, name, return_type, *parameters):
        if hasattr(self.library, name):
            return _api(self.library, name, return_type, *parameters)
        address = self.get_proc(name.encode('ascii'))
        if not address or address in (1, 2, 3, ct.c_void_p(-1).value):
            raise RuntimeError(f'De grafische driver biedt {name} niet aan')
        return ct.WINFUNCTYPE(return_type, *parameters)(address)

    def _load_functions(self):
        uint, integer, fp, ptr = ct.c_uint, ct.c_int, ct.c_float, ct.c_void_p
        ids = ct.POINTER(uint)
        signed_size = ct.c_ssize_t
        specs = (
            ('enable', 'Enable', None, uint), ('disable', 'Disable', None, uint),
            ('viewport', 'Viewport', None, integer, integer, integer, integer),
            ('clear_color', 'ClearColor', None, fp, fp, fp, fp), ('clear', 'Clear', None, uint),
            ('gen_buffer', 'GenBuffers', None, integer, ids), ('delete_buffer', 'DeleteBuffers', None, integer, ids),
            ('bind_buffer', 'BindBuffer', None, uint, uint), ('buffer_data', 'BufferData', None, uint, signed_size, ptr, uint),
            ('buffer_sub_data', 'BufferSubData', None, uint, signed_size, signed_size, ptr),
            ('gen_vao', 'GenVertexArrays', None, integer, ids), ('delete_vao', 'DeleteVertexArrays', None, integer, ids),
            ('bind_vao', 'BindVertexArray', None, uint),
            ('enable_attribute', 'EnableVertexAttribArray', None, uint),
            ('attribute', 'VertexAttribPointer', None, uint, integer, uint, ct.c_ubyte, integer, ptr),
            ('divisor', 'VertexAttribDivisor', None, uint, uint),
            ('draw', 'DrawArraysInstanced', None, uint, integer, integer, integer),
            ('use', 'UseProgram', None, uint), ('location', 'GetUniformLocation', integer, uint, ct.c_char_p),
            ('float1', 'Uniform1f', None, integer, fp), ('float2', 'Uniform2f', None, integer, fp, fp),
            ('float3', 'Uniform3f', None, integer, fp, fp, fp), ('int1', 'Uniform1i', None, integer, integer),
            ('read', 'ReadPixels', None, integer, integer, integer, integer, uint, uint, ptr),
            ('get_error', 'GetError', uint),
        )
        for attribute, export, result, *parameters in specs:
            setattr(self, attribute, self.function(f'gl{export}', result, *parameters))

    def _program(self):
        uint, integer, ptr = ct.c_uint, ct.c_int, ct.c_void_p
        length = ct.POINTER(integer)
        create = self.function('glCreateShader', uint, uint)
        source = self.function('glShaderSource', None, uint, integer, ct.POINTER(ct.c_char_p), ptr)
        compile_shader = self.function('glCompileShader', None, uint)
        status = self.function('glGetShaderiv', None, uint, uint, length)
        shader_log = self.function('glGetShaderInfoLog', None, uint, integer, length, ptr)
        attach = self.function('glAttachShader', None, uint, uint)
        delete = self.function('glDeleteShader', None, uint)
        link = self.function('glLinkProgram', None, uint)
        program = self.function('glCreateProgram', uint)()
        shaders = []
        try:
            for kind, content in ((0x8B31, _VERTEX), (0x8B30, _FRAGMENT)):
                shader = create(kind)
                shaders.append(shader)
                encoded = ct.c_char_p(content.encode('ascii'))
                source(shader, 1, ct.byref(encoded), None)
                compile_shader(shader)
                self._check_shader(status, shader_log, shader, 0x8B81)
                attach(program, shader)
            link(program)
            self._check_shader(self.function('glGetProgramiv', None, uint, uint, length),
                               self.function('glGetProgramInfoLog', None, uint, integer, length, ptr), program, 0x8B82)
            return program
        finally:
            for shader in shaders:
                delete(shader)

    @staticmethod
    def _check_shader(status, log, identifier, kind):
        success = ct.c_int()
        status(identifier, kind, ct.byref(success))
        if not success.value:
            message = ct.create_string_buffer(4096)
            log(identifier, len(message), None, message)
            raise RuntimeError(f'OpenGL shader: {message.value.decode(errors="replace")}')

    def _upload(self, values, frequency):
        identifier = ct.c_uint()
        self.gen_buffer(1, ct.byref(identifier))
        self.bind_buffer(0x8892, identifier.value)
        raw = (ct.c_float * len(values)).from_buffer(values)
        self.buffer_data(0x8892, len(values)*4, raw, frequency)
        return identifier.value

    def _batch(self, vertices, instances, mode, ids):
        vao = ct.c_uint()
        self.gen_vao(1, ct.byref(vao))
        self.bind_vao(vao.value)
        vertex = self._upload(vertices, 0x88E4)
        for index, offset in ((0, 0), (1, 12)):
            self.enable_attribute(index)
            self.attribute(index, 3, 0x1406, 0, 24, ct.c_void_p(offset))
        instance = self._upload(instances, 0x88E8)
        for index, size, offset in ((2,3,0), (3,3,3), (4,3,6), (5,3,9), (6,3,12), (7,3,15), (8,2,18)):
            self.enable_attribute(index)
            self.attribute(index, size, 0x1406, 0, STRIDE*4, ct.c_void_p(offset*4))
            self.divisor(index, 1)
        for row, identifier in enumerate(ids):
            self.slots[identifier].append((instance, row))
        return _Batch(vao.value, vertex, instance, len(vertices)//6, len(ids), mode,
                      (len(vertices) + len(instances))*4)

    def replace_scene(self, view):
        self.activate(self.dc, self.context)
        self._clear_scene()
        batches = defaultdict(lambda: (array('f'), []))
        for identifier, instance in view.instances.items():
            definition = view.definitions[instance.definition_id]
            record = view._record(instance)
            modes = ['cylinder' if definition.kind == 'cylinder' else 'block', 'point']
            if definition.mesh is not None:
                modes.append(('mesh', definition.id))
            for group in modes:
                rows, ids = batches[group]
                rows.extend(record)
                ids.append(identifier)
        for group, (instances, ids) in batches.items():
            if group == 'block':
                vertices, mode = _cube(), 0
            elif group == 'cylinder':
                vertices, mode = _cylinder(), 0
            elif group == 'point':
                vertices, mode = array('f', (0, 0, 0, 0, 0, 1)), 2
            else:
                vertices, mode = _asset(view.definitions[group[1]].mesh), 1
            self.batches.append(self._batch(vertices, instances, mode, ids))
        if self.get_error():
            raise RuntimeError('De driver kon de instanced scènebuffers niet laden')

    def update(self, identifier, data):
        self.activate(self.dc, self.context)
        raw = (ct.c_float * STRIDE).from_buffer(data)
        for buffer, row in self.slots[identifier]:
            self.bind_buffer(0x8892, buffer)
            self.buffer_sub_data(0x8892, row*STRIDE*4, STRIDE*4, raw)

    def _clear_scene(self):
        for batch in self.batches:
            self.delete_vao(1, ct.byref(ct.c_uint(batch.vao)))
            buffers = (ct.c_uint * 2)(batch.vertex_buffer, batch.instance_buffer)
            self.delete_buffer(2, buffers)
        self.batches.clear()
        self.slots.clear()

    def render(self, view, width, height, picking=None):
        if not self.activate(self.dc, self.context):
            raise RuntimeError('WGL-context is niet meer beschikbaar')
        self.viewport(0, 0, width, height)
        self.clear_color(*(0, 0, 0, 1) if picking else (.078, .133, .2, 1))
        self.clear(0x4100)  # Colour and depth buffers
        self.use(self.program)
        right, up, front = _camera(view.yaw, view.pitch)
        scale = view._scale(width, height)
        for name, vector in (('right', right), ('up', up), ('front', front)):
            self.float3(self.uniform[name], *vector)
        self.float3(self.uniform['map'], 2*scale/width, 2*scale/height, .48/view.radius)
        self.float2(self.uniform['pan'], 2*view.pan[0]/width, -2*view.pan[1]/height)
        self.float1(self.uniform['pixels'], scale)
        self.int1(self.uniform['selected'], view.indices.get(view.selected, -1))
        self.int1(self.uniform['picking'], int(picking is not None))
        for batch in self.batches:
            self.int1(self.uniform['mode'], batch.mode)
            self.bind_vao(batch.vao)
            self.draw(0x0000 if batch.mode == 2 else 0x0004, 0, batch.vertices, batch.count)
        if picking is not None:
            pixel = (ct.c_ubyte * 4)()
            self.read(picking[0], height - 1 - picking[1], 1, 1, 0x1908, 0x1401, pixel)
            return pixel[0] | pixel[1] << 8 | pixel[2] << 16
        started = perf_counter_ns()
        if not self.swap(self.dc):
            raise RuntimeError('WGL SwapBuffers mislukte')
        return (perf_counter_ns() - started) / 1e6

    def close(self):
        if self.context:
            self.activate(None, None)
            self.delete(self.context)
            self.context = None
        if self.dc:
            self.release(self.window, self.dc)
            self.dc = None


class AssemblyView(tk.Frame):
    """Shared visual definitions and instance transforms with interactive CAD navigation."""

    def __init__(self, parent, *, on_select=None, **options):
        options.setdefault('background', BACKGROUND)
        super().__init__(parent, **options)
        self.on_select = on_select
        self.definitions = {}
        self.instances = {}
        self.indices = {}
        self._ids = ('',)
        self._boxes = {}
        self.origin, self.radius = (0, 0, 0), 1
        self.yaw, self.pitch, self.zoom, self.pan = -pi/3, pi/5, 1, (0, 0)
        self.selected = None
        self._last = None
        self._dragged = False
        self._scheduled = None
        self._gl = None
        self._fallback = None
        self._dirty = True
        self._upload_bytes = 0
        self.backend_info = {'backend': 'wacht op viewport', 'hardware': False}
        self.frame_stats = {}
        self._bind_input(self)
        self.bind('<Configure>', self._queue_frame)
        self.bind('<Expose>', self._queue_frame)
        self.bind('<Map>', self._queue_frame)
        self.bind('<Destroy>', self._destroy)

    def _bind_input(self, widget):
        for button in (1, 2, 3):
            widget.bind(f'<ButtonPress-{button}>', self._start)
            widget.bind(f'<B{button}-Motion>', self._orbit if button == 1 else self._translate)
            widget.bind(f'<ButtonRelease-{button}>', self._select if button == 1 else self._release)
        widget.bind('<MouseWheel>', self._wheel)
        widget.bind('<Button-4>', self._wheel)
        widget.bind('<Button-5>', self._wheel)

    def set_scene(self, definitions, instances, *, fit=True):
        definitions = definitions.values() if hasattr(definitions, 'values') else definitions
        instances = instances.values() if hasattr(instances, 'values') else instances
        self.definitions = {item.id: item for item in definitions}
        self._boxes = {name: _local_box(item) for name, item in self.definitions.items()}
        self.instances = {item.id: item for item in instances}
        if len(self.instances) >= 2**24:
            raise ValueError('Te veel occurrences voor de selectie-ID-buffer')
        self._ids = ('', *self.instances)
        self.indices = {name: index for index, name in enumerate(self._ids) if index}
        self._dirty = True
        self.origin, self.radius = _frame_box(self.instances.values(), self._boxes)
        if self.selected not in self.instances:
            self.selected = None
        if fit:
            self.zoom, self.pan = 1, (0, 0)
        self._queue_frame()

    def set_definition(self, definition):
        if self.definitions.get(definition.id) is definition:
            return
        self._boxes[definition.id] = _local_box(definition)
        self.definitions[definition.id] = definition
        self._dirty = True
        self._queue_frame()

    def set_instance(self, instance):
        previous = self.instances.get(instance.id)
        if previous is None:
            self.set_scene(self.definitions, (*self.instances.values(), instance), fit=False)
            return
        self.instances[instance.id] = instance
        if previous.definition_id != instance.definition_id:
            self._dirty = True
        if self._gl is not None and not self._dirty:
            self._gl.update(instance.id, self._record(instance))
            self._upload_bytes += STRIDE * 4 * len(self._gl.slots[instance.id])
        self._queue_frame()

    def _record(self, instance):
        return _record(instance, self.definitions[instance.definition_id], self._boxes[instance.definition_id],
                       self.origin, self.indices[instance.id])

    def fit(self):
        origin, radius = _frame_box(self.instances.values(), self._boxes)
        self._dirty = self._dirty or origin != self.origin
        self.origin, self.radius, self.zoom, self.pan = origin, radius, 1, (0, 0)
        self._queue_frame()

    def set_highlight(self, identifier):
        self.selected = identifier
        self._queue_frame()

    def set_camera(self, yaw, pitch, zoom=1.0):
        self.yaw, self.pitch, self.zoom = yaw, max(-1.55, min(pitch, 1.55)), max(.08, min(zoom, 300))
        self._queue_frame()

    def _scale(self, width, height):
        return .43 * min(width, height) * self.zoom / self.radius

    def _queue_frame(self, _event=None):
        if self._scheduled is None:
            self._scheduled = self.after(16, self.present)

    def _use_fallback(self, error):
        if self._gl is not None:
            self._gl.close()
            self._gl = None
        self.backend_info = {'backend': 'Tk CPU fallback · gesamplede omhullingen',
                             'hardware': False, 'reason': str(error)}
        if self._fallback is None:
            self._fallback = tk.Canvas(self, background=BACKGROUND, highlightthickness=0)
            self._fallback.place(relwidth=1, relheight=1)
            self._bind_input(self._fallback)

    def present(self):
        """Draw once and report wall time, including SwapBuffers where available."""

        if self._scheduled is not None:
            self.after_cancel(self._scheduled)
            self._scheduled = None
        width, height = self.winfo_width(), self.winfo_height()
        if width < 2 or height < 2 or not self.winfo_viewable():
            return self.frame_stats
        started = perf_counter_ns()
        if self._gl is None and self._fallback is None:
            try:
                self._gl = _OpenGL(self.winfo_id())
                self.backend_info = self._gl.info
            except (OSError, RuntimeError, ValueError) as error:
                self._use_fallback(error)
        swap_ms = None
        draw_calls, buffers = 0, 0
        if self._gl is not None:
            try:
                if self._dirty:
                    self._gl.replace_scene(self)
                    self._dirty = False
                    self._upload_bytes = sum(batch.bytes for batch in self._gl.batches)
                draw_calls = len(self._gl.batches)
                buffers = sum(batch.bytes for batch in self._gl.batches)
                swap_ms = self._gl.render(self, width, height)
            except (OSError, RuntimeError) as error:
                self._use_fallback(error)
        displayed = self._draw_fallback(width, height) if self._fallback is not None else None
        self.frame_stats = {
            'frame_ms': (perf_counter_ns() - started)/1e6, 'swap_ms': swap_ms,
            'instances': len(self.instances), 'definitions': len(self.definitions),
            'draw_calls': draw_calls, 'buffer_bytes': buffers, 'upload_bytes': self._upload_bytes,
            'fallback_drawn': displayed, **self.backend_info,
        }
        self._upload_bytes = 0
        return self.frame_stats

    def _draw_fallback(self, width, height):
        canvas = self._fallback
        canvas.delete('all')
        right, up, front = _camera(self.yaw, self.pitch)
        scale = self._scale(width, height)
        center_x, center_y = width/2 + self.pan[0], height/2 + self.pan[1]
        step = max(1, ceil(len(self.instances) / 900))
        visible = []
        for index in range(1, len(self._ids), step):
            item = self.instances[self._ids[index]]
            if not item.visibility:
                continue
            center, size = self._boxes[item.definition_id]
            rotation = _rotation(item.rotation)
            position = tuple(item.translation[i] - self.origin[i] + _dot(rotation[i*3:i*3+3], center)
                             for i in range(3))
            x, y = center_x + scale*_dot(position, right), center_y - scale*_dot(position, up)
            radius = max(1, scale*max(size)/2)
            if x+radius >= 0 and y+radius >= 0 and x-radius <= width and y-radius <= height:
                visible.append((_dot(position, front), x, y, radius, index))
        for _, x, y, radius, index in sorted(visible):
            color = '#e9a466' if self._ids[index] == self.selected else '#80a7cb'
            canvas.create_rectangle(x-radius, y-radius, x+radius, y+radius, fill=color,
                                    outline='#456889', tags=(f'instance:{index}',))
        canvas.create_text(14, height-14, anchor='sw', text='CPU-proxy · gesamplede omhullingen', fill='#bdd0e3')
        return len(visible)

    def _start(self, event):
        self._last = event.x, event.y
        self._dragged = False

    def _drag(self, event):
        if self._last is None:
            return None
        dx, dy = event.x - self._last[0], event.y - self._last[1]
        if not self._dragged and abs(dx) + abs(dy) < 4:
            return None
        self._last = event.x, event.y
        self._dragged = True
        return dx, dy

    def _orbit(self, event):
        delta = self._drag(event)
        if delta is not None:
            dx, dy = delta
            self.set_camera(self.yaw - dx*.012, self.pitch + dy*.012, self.zoom)

    def _translate(self, event):
        delta = self._drag(event)
        if delta is not None:
            self.pan = self.pan[0] + delta[0], self.pan[1] + delta[1]
            self._queue_frame()

    def _release(self, _event):
        self._last = None

    def _select(self, event):
        if self._last is not None and not self._dragged:
            identifier = None
            width, height = self.winfo_width(), self.winfo_height()
            if self._gl is not None and 0 <= event.x < width and 0 <= event.y < height:
                if self._dirty:
                    self.present()
                if self._gl is not None:
                    line = self._gl.render(self, width, height, picking=(event.x, event.y))
                    identifier = self._ids[line] if 0 < line < len(self._ids) else None
            elif self._fallback is not None:
                for item in reversed(self._fallback.find_overlapping(event.x, event.y, event.x, event.y)):
                    for tag in self._fallback.gettags(item):
                        if tag.startswith('instance:'):
                            identifier = self._ids[int(tag.split(':')[1])]
                    if identifier is not None:
                        break
            self.set_highlight(identifier)
            if self.on_select is not None:
                self.on_select(identifier)
        self._release(event)

    def _wheel(self, event):
        steps = (1 if event.num == 4 else -1) if event.num in (4, 5) else event.delta / 120
        zoom = max(.08, min(300, self.zoom * 1.15**max(-8, min(8, steps))))
        ratio = zoom/self.zoom
        x, y = event.x - self.winfo_width()/2, event.y - self.winfo_height()/2
        self.pan = x + (self.pan[0] - x)*ratio, y + (self.pan[1] - y)*ratio
        self.set_camera(self.yaw, self.pitch, zoom)
        return 'break'

    def _destroy(self, event):
        if event.widget is self:
            if self._scheduled is not None:
                self.after_cancel(self._scheduled)
                self._scheduled = None
            if self._gl is not None:
                self._gl.close()
                self._gl = None
