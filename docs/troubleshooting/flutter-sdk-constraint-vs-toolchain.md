# Flutter pubspec의 Dart ^3.13 요구가 쓸 수 있는 툴체인(3.12)과 맞지 않았고, CI는 stable을 따라가다 깨졌음

## 문제(왜 중요했나)

`frontend/pubspec.yaml`이 Dart `^3.13.0`을 요구해서, Flutter 3.44.0(Dart 3.12.0) 환경에서는 `flutter pub get`부터 실패했어요.
2차 작업에서는 임시 복사본의 제약만 낮춰 검사했기 때문에 저장소 그대로는 검증되지 않은 상태였어요.
CI는 `stable` 채널을 버전 없이 써서, Flutter 3.50.1이 나오자 코드 변경 없이 `flutter analyze`가 실패했어요
(`package:flutter/material.dart` 폐기 info 15건, #12·#13의 Frontend CI 실패 원인).

## 분석

- 의존성의 SDK 요구 확인(`~/.pub-cache` 각 패키지 pubspec): 앱 의존성 중 가장 높은 요구는 `path_provider_foundation` 2.6.0의
  Dart `^3.10.3` / Flutter `>=3.38.4`. 3.13을 요구하는 의존성은 없었어요.
- 코드: Flutter 3.44.0(Dart 3.12.0)에서 저장소 그대로 `pub get`, `analyze`(No issues), `test`가 통과했어요.
- 3.10~3.11 툴체인은 실행해 보지 않아서, 확인한 3.12를 하한으로 정했어요.

## 조치

- `environment.sdk: ^3.12.0`, `pubspec.lock`은 3.44.0의 `flutter_test` 고정 버전으로 다시 풀림(clock 1.1.2, matcher 0.12.19 등 패치 하향).
- `.github/workflows/frontend-ci.yaml`: `flutter-version: "3.44.0"` 고정 + pubspec 하한이 `^3.12.0`인지 확인하는 단계.
- 4차 PR `fix(frontend): Dart SDK 하한을 ...` 커밋

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| Flutter 3.44.0에서 저장소 그대로 `flutter pub get` | 실패 (SDK 제약) | 성공 |
| `flutter analyze` (3.44.0) | 임시 복사본에서만 확인 | No issues |
| CI Frontend (Analyze & Test) | 실패 (stable 3.50.1, info 15건) | 통과 (#14, Flutter 3.44.0, No issues) |

측정 방법: Docker `ghcr.io/cirruslabs/flutter:3.44.0`에서 실행한 출력. `material_ui`로 옮기는 작업(3.47+ 대응)은 하지 않았어요.
