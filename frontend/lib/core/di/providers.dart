import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';

import '../auth/auth_state_provider.dart';
import '../network/api_client.dart';
import '../network/ws_client.dart';

/// 앱 전역 의존성 루트. feature별 provider는 이 값들을 참조해 조립한다.
final secureStorageProvider = Provider((ref) => const FlutterSecureStorage());

final apiClientProvider = Provider((ref) => ApiClient(
      ref.watch(secureStorageProvider),
      // 401을 받으면 인증 상태를 되돌린다 -> main.dart가 자동으로 LoginScreen으로 전환한다.
      onUnauthorized: () => ref.read(authStateProvider.notifier).logout(),
    ));

/// 로그인 상태가 바뀌면 다시 만들어진다 — 로그인 직후 새 토큰으로 연결하고, 로그아웃하면 연결을 닫는다.
final liveWsClientProvider = Provider<LiveWsClient>((ref) {
  final authenticated = ref.watch(authStateProvider) == AuthStatus.authenticated;
  final storage = ref.watch(secureStorageProvider);
  final client = LiveWsClient(
    readToken: () async => authenticated ? storage.read(key: 'access_token') : null,
    // 서버가 토큰을 거부하면(4401) REST의 401과 똑같이 로그아웃한다.
    onUnauthorized: () => ref.read(authStateProvider.notifier).logout(),
  );
  client.connect();
  ref.onDispose(client.dispose);
  return client;
});

/// 백엔드 알림(주문 체결/거부/접수 불명, 일일 손실 한도 등)을 화면에 띄우기 위한 스트림.
final liveNotificationsProvider = StreamProvider<Map<String, dynamic>>(
  (ref) => ref.watch(liveWsClientProvider).notifications,
);
