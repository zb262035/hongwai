import 'dart:async';
import 'dart:convert';
import 'dart:ffi';
import 'dart:io';
import 'file:///C:/hongwai-next-rustdesk/flutter/lib/generated_bridge.dart';

Future<void> main(List<String> args) async {
  if (args.isNotEmpty && (args.length != 1 || args.single != '--local-build')) {
    stderr.writeln('Usage: p0_native_version_probe.dart [--local-build]');
    exit(2);
  }
  final localBuild = args.isNotEmpty;
  final libraryPath = localBuild
      ? 'C:/hongwai-next-rustdesk/target/release/librustdesk.dll'
      : 'C:/hongwai-next-tools/rustdesk-native-version-probe/librustdesk.dll';
  final library = DynamicLibrary.open(libraryPath);
  final bridge = RustdeskImpl(library);
  final version = await bridge.mainGetVersion().timeout(const Duration(seconds: 10));
  stdout.writeln(jsonEncode({'function': 'mainGetVersion', 'version': version, 'expected': '1.5.3', 'passed': version == '1.5.3', 'library': libraryPath, 'local_build': localBuild, 'scope': 'Read-only version query; no mainInit, connection, service or hardware action'}));
  exit(version == '1.5.3' ? 0 : 1);
}
