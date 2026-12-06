import 'dart:async';
import 'dart:convert';
import 'dart:ffi';
import 'dart:io';
import 'package:uuid/uuid.dart';
import 'file:///C:/hongwai-next-rustdesk/flutter/lib/generated_bridge.dart';

Future<void> main(List<String> args) async {
  if (args.isNotEmpty && (args.length != 1 || !['--local-build', '--receiver'].contains(args.single))) {
    stderr.writeln('Usage: p0_native_version_probe.dart [--local-build|--receiver]');
    exit(2);
  }
  final localBuild = args.isNotEmpty;
  final receiver = args.isNotEmpty && args.single == '--receiver';
  final libraryPath = receiver
      ? 'C:/hongwai-next/rustdesk-p0/target/release/librustdesk.dll'
      : localBuild
      ? 'C:/hongwai-next-rustdesk/target/release/librustdesk.dll'
      : 'C:/hongwai-next-tools/rustdesk-native-version-probe/librustdesk.dll';
  final library = DynamicLibrary.open(libraryPath);
  final bridge = RustdeskImpl(library);
  final version = await bridge.mainGetVersion().timeout(const Duration(seconds: 10));
  final rejected = <String>[];
  if (receiver) {
    for (final mode in ['file', 'terminal', 'port-forward', 'camera']) {
      final error = bridge.sessionAddSync(
        sessionId: UuidValue('00000000-0000-4000-8000-000000000001'),
        id: 'p0-policy-probe', isFileTransfer: mode == 'file',
        isViewCamera: mode == 'camera', isPortForward: mode == 'port-forward',
        isRdp: false, isTerminal: mode == 'terminal', switchUuid: '',
        forceRelay: false, password: '', isSharedPassword: false, loginMethod: '',
      );
      if (!error.contains('screen-viewing sessions only')) {
        throw StateError('Receiver failed to reject $mode: $error');
      }
      rejected.add(mode);
    }
  }
  stdout.writeln(jsonEncode({'function': 'mainGetVersion', 'version': version, 'expected': '1.5.3', 'passed': version == '1.5.3', 'library': libraryPath, 'local_build': localBuild, 'rejected_connection_modes': rejected, 'scope': 'Version query and optional rejected receiver sessions; no mainInit, connection, service or hardware action'}));
  exit(version == '1.5.3' ? 0 : 1);
}
