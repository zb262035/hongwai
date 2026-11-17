import 'dart:async';
import 'dart:convert';
import 'dart:ffi';
import 'dart:io';
import 'file:///C:/hongwai-next-rustdesk/flutter/lib/generated_bridge.dart';

Future<void> main() async {
  final library = DynamicLibrary.open('C:/hongwai-next-tools/rustdesk-native-version-probe/librustdesk.dll');
  final bridge = RustdeskImpl(library);
  final version = await bridge.mainGetVersion().timeout(const Duration(seconds: 10));
  stdout.writeln(jsonEncode({'function': 'mainGetVersion', 'version': version, 'expected': '1.5.3', 'passed': version == '1.5.3', 'scope': 'Read-only version query against the upstream release DLL; no mainInit, connection, service or hardware action'}));
  exit(version == '1.5.3' ? 0 : 1);
}
