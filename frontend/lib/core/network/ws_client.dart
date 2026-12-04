import 'dart:async';
import 'dart:convert';
import 'dart:math';

import 'package:web_socket_channel/web_socket_channel.dart';

import '../constants/api_constants.dart';

/// 백엔드 /ws/live 채널 구독. 시세·주문 상태 변경·알림을 실시간으로 받아
/// market_watch, orders 등 여러 feature의 provider가 이 스트림을 공유해 구독한다.
///
/// 백엔드는 `/ws/live?token=<access_token>`으로 JWT를 받는다 (WebSocket 핸드셰이크에 커스텀 헤더를
/// 붙이기 어려워서). 토큰이 없으면 연결하지 않고, 서버가 4401(토큰 거부)로 닫으면 재연결하지
/// 않고 onUnauthorized로 알린다 — 만료된 토큰으로 30초마다 재시도하지 않게 한다.
class LiveWsClient {
  LiveWsClient({
    required this.readToken,
    this.onUnauthorized,
    WebSocketChannel Function(Uri uri)? connector,
    this.wsUrl = ApiConstants.wsUrl,
  }) : _connector = connector ?? WebSocketChannel.connect;

  final Future<String?> Function() readToken;
  final WebSocketChannel Function(Uri uri) _connector;
  final String wsUrl;
  final void Function()? onUnauthorized;

  WebSocketChannel? _channel;
  final _controller = StreamController<Map<String, dynamic>>.broadcast();

  int _reconnectAttempts = 0;
  bool _reconnectScheduled = false;
  bool _disposed = false;

  static const _baseDelay = Duration(seconds: 1);
  static const _maxDelay = Duration(seconds: 30);

  /// 서버가 토큰을 거부할 때 쓰는 close code (backend/app/ws/router.py).
  static const unauthorizedCloseCode = 4401;

  Stream<Map<String, dynamic>> get stream => _controller.stream;

  /// 백엔드 알림(주문 체결/거부/접수 불명 등). 시세(type == 'price')는 제외한다.
  Stream<Map<String, dynamic>> get notifications =>
      stream.where((event) => event['type'] != 'price' && event['message'] is String);

  /// 기존 쿼리 파라미터는 유지하고 token만 덧붙인다.
  static Uri buildUri(String wsUrl, String token) {
    final base = Uri.parse(wsUrl);
    return base.replace(queryParameters: {...base.queryParameters, 'token': token});
  }

  Future<void> connect() async {
    _reconnectScheduled = false;
    if (_disposed) return;
    String? token;
    try {
      token = await readToken();
    } catch (_) {
      token = null; // 저장소를 읽지 못하면 연결하지 않는다 (다음 로그인 때 provider가 다시 만든다)
    }
    if (token == null || token.isEmpty) return; // 로그인 전에는 연결하지 않는다
    if (_disposed) return;

    final channel = _connector(buildUri(wsUrl, token));
    _channel = channel;
    channel.stream.listen(
      (raw) {
        // 메시지를 정상적으로 받았다는 건 연결이 살아있다는 뜻이므로, 다음 끊김에 대비해 백오프를 리셋한다.
        _reconnectAttempts = 0;
        try {
          final decoded = jsonDecode(raw as String);
          if (decoded is Map<String, dynamic>) _controller.add(decoded);
        } on FormatException {
          // 해석할 수 없는 메시지는 버린다 (연결은 유지).
        }
      },
      onError: (_) => _reconnect(),
      onDone: () {
        if (channel.closeCode == unauthorizedCloseCode) {
          onUnauthorized?.call();
          return;
        }
        _reconnect();
      },
    );
  }

  void _reconnect() {
    // 연결이 끊기면 onError와 onDone이 같은 끊김에 대해 둘 다 호출될 수 있어서,
    // 재연결이 중복 예약(동시에 여러 개의 WS 연결이 열리는 상황)되지 않도록 막는다.
    if (_reconnectScheduled || _disposed) return;
    _reconnectScheduled = true;
    Future.delayed(_nextDelay(), connect);
  }

  /// 1초 -> 2초 -> 4초 -> 8초 -> 16초 -> 30초(상한)로 지수적으로 늘어나는 재연결 지연.
  Duration _nextDelay() {
    final multiplier = pow(2, _reconnectAttempts).toInt();
    _reconnectAttempts++;
    final delay = _baseDelay * multiplier;
    return delay > _maxDelay ? _maxDelay : delay;
  }

  void dispose() {
    _disposed = true;
    _channel?.sink.close();
    _controller.close();
  }
}
