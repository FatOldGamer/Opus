"""Generate x64 MSVC import libraries for the exact OCCT DLLs in the OCP wheel."""

import argparse
import json
from pathlib import Path
import re
from struct import error as StructError, unpack_from
from subprocess import PIPE, STDOUT, run
from tempfile import TemporaryDirectory


TOOLKITS = ('TKernel', 'TKMath', 'TKG2d', 'TKG3d', 'TKGeomBase', 'TKBRep',
            'TKGeomAlgo', 'TKTopAlgo', 'TKPrim', 'TKBO', 'TKBool', 'TKFillet', 'TKOffset')
_EXECUTABLE = 0x20000000
_DATA = 0x000000C0  # initialized or uninitialized data
_SYMBOL = re.compile(r'[A-Za-z0-9_?$@]+')


class _PeImage:
    def __init__(self, path):
        self.content = path.read_bytes()
        try:
            (pe,) = unpack_from('<I', self.content, 0x3c)
            machine, section_count, _, _, _, optional_size, characteristics = unpack_from(
                '<HHIIIHH', self.content, pe + 4,
            )
            optional = pe + 24
            (magic,) = unpack_from('<H', self.content, optional)
            if (self.content[:2] != b'MZ' or self.content[pe:pe + 4] != b'PE\x00\x00'
                    or machine != 0x8664 or magic != 0x20b or not characteristics & 0x2000):
                raise ValueError(f'Expected an x64 PE DLL: {path.name}')
            (directory_count,) = unpack_from('<I', self.content, optional + 108)
            if optional_size < 120 or not directory_count:
                raise ValueError(f'No export directory in {path.name}')
            self.export_rva, self.export_size = unpack_from('<II', self.content, optional + 112)
            self.sections = []
            table = optional + optional_size
            for index in range(section_count):
                _, virtual_size, address, raw_size, file_offset, _, _, _, _, flags = unpack_from(
                    '<8sIIIIIIHHI', self.content, table + index * 40,
                )
                self.sections.append((address, max(virtual_size, raw_size), raw_size, file_offset, flags))
            if not self.export_rva or self.export_size < 40:
                raise ValueError(f'Invalid export directory in {path.name}')
        except StructError as error:
            raise ValueError(f'Truncated PE DLL: {path.name}') from error

    def _section(self, rva):
        sections = [section for section in self.sections if section[0] <= rva < section[0] + section[1]]
        if len(sections) != 1:
            raise ValueError(f'Ambiguous or unmapped PE address 0x{rva:x}')
        return sections[0]

    def _raw(self, rva, size):
        address, _, raw_size, file_offset, _ = self._section(rva)
        start = rva - address
        if start + size > raw_size or file_offset + start + size > len(self.content):
            raise ValueError('PE export data extends beyond its section')
        return file_offset + start, min(file_offset + raw_size, len(self.content))

    def exports(self):
        directory, _ = self._raw(self.export_rva, 40)
        _, _, function_count, name_count, addresses_rva, names_rva, ordinals_rva = unpack_from(
            '<7I', self.content, directory + 12,
        )
        if not (function_count and name_count):
            raise ValueError('DLL exposes no named exports')
        addresses, _ = self._raw(addresses_rva, function_count * 4)
        names, _ = self._raw(names_rva, name_count * 4)
        ordinals, _ = self._raw(ordinals_rva, name_count * 2)
        exports = {}
        for index in range(name_count):
            (name_rva,) = unpack_from('<I', self.content, names + index * 4)
            start, end = self._raw(name_rva, 1)
            terminator = self.content.find(b'\x00', start, end)
            if terminator < 0:
                raise ValueError('Unterminated PE export name')
            name = self.content[start:terminator].decode('ascii')
            if not _SYMBOL.fullmatch(name) or name in exports:
                raise ValueError(f'Unexpected PE export name {name!r}')
            (ordinal_index,) = unpack_from('<H', self.content, ordinals + index * 2)
            if ordinal_index >= function_count:
                raise ValueError(f'Invalid ordinal for {name}')
            (rva,) = unpack_from('<I', self.content, addresses + ordinal_index * 4)
            if self.export_rva <= rva < self.export_rva + self.export_size:
                raise ValueError(f'Unexpected forwarded OCCT export {name}')
            flags = self._section(rva)[-1]
            if not flags & (_EXECUTABLE | _DATA):
                raise ValueError(f'Unknown section type for {name}')
            exports[name] = not bool(flags & _EXECUTABLE)
        return exports


def _wheel_dll(directory, toolkit):
    pattern = re.compile(rf'{toolkit}-[0-9a-f]{{32}}\.dll', re.IGNORECASE)
    candidates = [path for path in directory.iterdir() if path.is_file() and pattern.fullmatch(path.name)]
    if len(candidates) != 1:
        raise ValueError(f'Expected exactly one hashed wheel DLL for {toolkit}, found {len(candidates)}')
    return candidates[0]


def generate(dll_directory, output_directory, lib_exe):
    """Publish the complete toolkit set only after every import library builds."""
    dll_directory, output_directory, lib_exe = map(Path, (dll_directory, output_directory, lib_exe))
    if not lib_exe.is_absolute() or not lib_exe.is_file() or lib_exe.name.casefold() != 'lib.exe':
        raise ValueError('Choose an absolute path to the MSVC lib.exe')
    if not dll_directory.is_dir():
        raise ValueError('Choose the OCP wheel DLL directory')
    output_directory.mkdir(parents=True, exist_ok=True)
    report = {}
    with TemporaryDirectory(prefix='.wheel-imports-', dir=output_directory) as work:
        work = Path(work).resolve()
        for toolkit in TOOLKITS:
            library = _wheel_dll(dll_directory, toolkit)
            try:
                exports = _PeImage(library).exports()
            except ValueError as error:
                raise ValueError(f'{library.name}: {error}') from error
            definition = work / f'{toolkit}.def'
            records = ''.join(f'    {name}{" DATA" if data else ""}\n' for name, data in exports.items())
            definition.write_text(f'LIBRARY "{library.name}"\nEXPORTS\n{records}', encoding='ascii')
            target = work / f'{toolkit}.lib'
            completed = run([str(lib_exe), '/nologo', '/machine:x64', f'/def:{definition}', f'/out:{target}'],
                            stdout=PIPE, stderr=STDOUT, check=False)
            if completed.returncode or not target.is_file() or not target.stat().st_size:
                raise RuntimeError(f'{toolkit}: MSVC lib.exe failed\n{completed.stdout.decode(errors="replace")}')
            report[toolkit] = {'dll': library.name, 'exports': len(exports), 'data_exports': sum(exports.values())}
        for toolkit in TOOLKITS:
            (work / f'{toolkit}.lib').replace(output_directory / f'{toolkit}.lib')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll_directory', type=Path)
    parser.add_argument('output_directory', type=Path)
    parser.add_argument('--lib-exe', required=True, type=Path)
    arguments = parser.parse_args()
    try:
        report = generate(arguments.dll_directory, arguments.output_directory, arguments.lib_exe)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
