import 'dart:async';

import 'package:flutter_test/flutter_test.dart';
import 'package:quantpilot/core/network/ws_client.dart';
import 'package:web_socket_channel/web_socket_channel.dart';

/// 네트워크 없이 LiveWsClient를 검증하기 위한 가짜 채널.
class _FakeChannel implements WebSocketChannel {
  _FakeChannel(this.uri);

  final Uri uri;
  final incoming = StreamController<dynamic>();
  int? fakeCloseCode;

  @override
  Stream get stream => incoming.stream;

  @override
  int? get closeCode => fakeCloseCode;

  @override
  WebSocketSink get sink => _FakeSink();

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

class _FakeSink implements WebSocketSink {
  @override
  Future close([int? closeCode, String? closeReason]) async {}

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

void main() {
  test('buildUri adds the token as a query parameter and keeps existing ones', () {
    final uri = LiveWsClient.buildUri('ws://host:8000/ws/live?x=1', 'abc.def');
    expect(uri.queryParameters, {'x': '1', 'token': 'abc.def'});
    expect(uri.path, '/ws/live');
  });

  test('connect sends the stored token to /ws/live', () async {
    final opened = <_FakeChannel>[];
    final client = LiveWsClient(
      readToken: () async => 'jwt-1',
      wsUrl: 'ws://localhost:8000/ws/live',
      connector: (uri) => (opened..add(_FakeChannel(uri))).last,
    );
    await client.connect();
    expect(opened.single.uri.toString(), 'ws://localhost:8000/ws/live?token=jwt-1');
    client.dispose();
  });

  test('does not connect without a token', () async {
    var connects = 0;
    final client = LiveWsClient(
      readToken: () async => null,
      connector: (uri) {
        connects++;
        return _FakeChannel(uri);
      },
    );
    await client.connect();
    expect(connects, 0);
    client.dispose();
  });

  test('server rejecting the token (4401) triggers logout instead of reconnecting', () async {
    final opened = <_FakeChannel>[];
    var unauthorized = 0;
    final client = LiveWsClient(
      readToken: () async => 'expired',
      onUnauthorized: () => unauthorized++,
      connector: (uri) => (opened..add(_FakeChannel(uri))).last,
    );
    await client.connect();
    opened.single
      ..fakeCloseCode = LiveWsClient.unauthorizedCloseCode
      ..incoming.close();
    await Future<void>.delayed(const Duration(milliseconds: 1200));
    expect(unauthorized, 1);
    expect(opened, hasLength(1)); // 재연결하지 않았다
    client.dispose();
  });

  test('notifications stream carries backend alerts but not price ticks', () async {
    final opened = <_FakeChannel>[];
    final client = LiveWsClient(
      readToken: () async => 'jwt',
      connector: (uri) => (opened..add(_FakeChannel(uri))).last,
    );
    final received = <Map<String, dynamic>>[];
    final sub = client.notifications.listen(received.add);
    await client.connect();
    opened.single.incoming
      ..add('{"type":"price","symbol":"005930","price":70000}')
      ..add('not json')
      ..add('{"type":"order_filled","message":"[paper] 005930 buy 1"}');
    await Future<void>.delayed(Duration.zero);
    expect(received, [
      {'type': 'order_filled', 'message': '[paper] 005930 buy 1'}
    ]);
    await sub.cancel();
    client.dispose();
  });
}
