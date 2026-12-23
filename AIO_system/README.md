# AIO System

<p align="center">
  <img src="src/ui/logo/logo_withwe.png" alt="WITHWE Logo" width="520" />
</p>

산업용 플라스틱 선별 라인을 위한 `All-In-One` 모니터링/제어 애플리케이션입니다.  
UI에서 RGB 카메라, 초분광(라인스캔) 이벤트, AI 추론, PLC 신호 전송 흐름을 한 화면에서 다룹니다.

## 1. 한눈에 보기

| 항목 | 내용 |
| --- | --- |
| 메인 실행 파일 | `app.py` |
| UI 프레임워크 | `PySide6` |
| AI 추론 | `Ultralytics YOLO` + TensorRT(`best.engine`) |
| 실시간 영상 | RGB 2채널 + 초분광 1채널 |
| PLC 연동 | XGT TCP 패킷(`src/function/XGT_run.py`) |
| 기본 실행 모드 | 시뮬레이터 모드 (`_use_linescan_simulator=True`) |

## 2. 주요 기능

- 대시보드: 시스템 상태 카드, 인버터 모니터링 값, 시작/정지/리셋 버튼
- 모니터링: RGB 카메라 스트림, 초분광 라인 이미지, 실시간 분류 카운트
- 제어 패널: 전체 시작/정지, 녹화/스냅샷(버튼 UI), 해상도 선택, 배출 순서(1~3) 설정
- 로그/IO 체크: 입력(I00~I31)·출력(O00~O31) 비트 상태와 레벨별 로그 뷰
- 장애 로그: 크래시 발생 시 `log/crash_log_YYMMDD(...)_HHMMSS.txt` 자동 생성

## 3. UI 예시 (그림형)

### 3-1. 메뉴 아이콘

| 대시보드 | 모니터링 | 설정 | 로그 |
| --- | --- | --- | --- |
| ![dashboard](src/ui/logo/home_page.png) | ![monitoring](src/ui/logo/monitoring_page.png) | ![setting](src/ui/logo/setting_page.png) | ![log](src/ui/logo/log_page.png) |

### 3-2. 전체 레이아웃

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│ Header: 로고 | 탭(대시보드/모니터링/설정/로그) | 상태 라벨 | 현재 시간       │
├───────────────┬──────────────────────────────────────────────────────────────┤
│ Left Sidebar  │ Main Contents                                                │
│ - 페이지 제목 │ - 대시보드: 상태카드 + 제어 패널                            │
│ - 서브탭      │ - 모니터링: 제어바 + RGB 카메라들 + 초분광 + 분류 통계      │
│ - 긴급정지    │ - 로그: IO 체크/로그 화면 전환                              │
└───────────────┴──────────────────────────────────────────────────────────────┘
```

### 3-3. 대시보드 와이어프레임

```text
[시스템상태][알람][피더][컨베이어]   ← 상단 상태 카드

[withwe_0][정지 버튼][운전 상태]
┌─────────────────────────────────────────────────────────────┐
│ 출력 주파수 | 출력 전류 | 출력 전압 | DC Link | 출력 파워 │
│                                                     ...     │
│ [리셋] [정지] [시작]                                        │
└─────────────────────────────────────────────────────────────┘
```

### 3-4. 로그/IO 와이어프레임

```text
좌측 서브탭: [IO 체크] [로그]

IO 체크:
  Input(I00~I31)  |  Output(O00~O31)
  LED 점등으로 ON/OFF 표시

로그:
  레벨 필터(전체/정보/경고/에러) + 로그 지우기 + 저장(버튼)
  타임스탬프 포함 실시간 로그 텍스트
```

## 4. 동작 흐름 (다이어그램)

### 4-1. 모니터링 시작 시퀀스

```mermaid
sequenceDiagram
    participant U as User
    participant UI as MonitoringPage
    participant APP as App
    participant CM as CommManager/Simulator
    participant CAM as CameraThread
    participant AI as BatchAIManager
    participant PLC as XGT PLC

    U->>UI: 전체 시작 클릭
    UI->>APP: on_monitoring_start()
    APP->>CM: start_hypercam()
    UI->>AI: start()
    UI->>CAM: RGB 카메라 start_camera()
    CAM->>AI: put_frame(frame)
    AI-->>CAM: detection result
    CM-->>UI: 라인 데이터/객체 이벤트
    CM->>PLC: 분류/사이즈 비트 ON-OFF
    CAM-->>UI: frame_ready(주석/박스 포함 영상)
```

### 4-2. 데이터 파이프라인

```mermaid
flowchart LR
    A[RGB Camera] --> B[CameraThread]
    B --> C[BatchAIManager]
    C --> D[Detection Box/Zone]
    D --> E[Monitoring UI]

    F[Hyperspectral Stream] --> G[CommManager]
    G --> H[Overlay/Classification]
    H --> E
    G --> I[XGT PLC Bit Write]
```

## 5. 폴더 구조

```text
AIO_system/
├─ app.py
├─ requirements.txt
├─ run_app.bat
├─ search/
│  ├─ search_ifname.py
│  └─ search_slave.py
├─ test/
│  ├─ ethercat_test.py
│  └─ serial_test.py
├─ src/
│  ├─ AI/
│  │  ├─ model/
│  │  │  ├─ best.engine
│  │  │  └─ weights/best.pt
│  │  ├─ cam/
│  │  ├─ tracking/
│  │  └─ AI_manager.py
│  ├─ function/
│  │  ├─ comm_manager.py
│  │  ├─ XGT_run.py
│  │  ├─ ethercat_manager.py
│  │  └─ modbus_manager.py
│  ├─ ui/
│  │  ├─ main_window.py
│  │  ├─ logo/
│  │  └─ page/
│  └─ utils/
│     ├─ config_util.py
│     └─ logger.py
└─ log/
```

## 6. 설치 및 실행

### 6-1. 사전 준비

- Windows 환경 권장 (Basler/pypylon, 장비 연동 코드 기준)
- Python 가상환경 생성
- `npcap-1.85.exe` 설치 (네트워크/저수준 장치 탐색 시 필요)

### 6-2. 의존성 설치

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 6-3. 실행

```powershell
python app.py
```

## 7. 실행 모드

### 7-1. 시뮬레이터 모드 (기본)

`app.py`에서 `_use_linescan_simulator = True`가 기본값입니다.  
초분광 스트림/객체 이벤트가 가상 데이터로 생성되므로, UI와 로직을 장비 없이 확인할 수 있습니다.

### 7-2. 실장비 모드

1. `app.py`의 `_use_linescan_simulator = False` 변경
2. `src/utils/config_util.py` 값 점검
3. PLC IP/Port 점검 (`src/function/XGT_run.py`)
4. 카메라/워크플로우/네트워크 인터페이스 준비

## 8. 운영 전 필수 설정 포인트

| 파일 | 키/위치 | 설명 |
| --- | --- | --- |
| `app.py` | `_use_linescan_simulator` | 시뮬레이터/실장비 모드 전환 |
| `src/utils/config_util.py` | `HOST`, `COMMAND_PORT`, `EVENT_PORT`, `DATA_STREAM_PORT` | 초분광 런타임 통신 대상 |
| `src/utils/config_util.py` | `WORKFLOW_PATH` | Breeze Runtime 워크플로우 XML 경로 |
| `src/utils/config_util.py` | `CAMERA_CONFIGS` | RGB 카메라 ROI/Box/타겟 클래스 |
| `src/function/XGT_run.py` | `XGTTester(ip, port)` | PLC 접속 주소 |
| `search/search_ifname.py` | 실행 스크립트 | EtherCAT 네트워크 어댑터 이름 확인 |
| `search/search_slave.py` | `master.open(...)` | 실제 어댑터 이름으로 수정 후 슬레이브 점검 |

## 9. 테스트/점검 스크립트

```powershell
# EtherCAT 어댑터 목록
python search/search_ifname.py

# EtherCAT 슬레이브 탐색 (어댑터 문자열 수정 후)
python search/search_slave.py

# Modbus 직렬 테스트 예시
python test/serial_test.py
```

### 초분광 모델 확인과 재생 테스트

`설정 → 카메라 제어 → 초분광 추론 모델`에서 신뢰하는 `.pkl` 파일이나 `model_bundle.json`을 선택합니다. 모델은 선택하거나 확인할 때 역직렬화되므로 출처가 확인된 파일만 사용하세요. 학습 환경에 맞춰 Python 3.11과 scikit-learn 1.8.0에서 검증했습니다.

1. **모델 확인**을 누르면 학습 입력 방식, 원본 밴드 수, 선택 밴드 수, 전처리, 클래스와 임계값을 표시합니다. PLS-DA, 선형·RBF SVM, 로지스틱 회귀, 랜덤 포레스트, Extra Trees를 지원합니다. 입력 방식이 기록되지 않은 구형 모델은 화면에서 학습 당시의 값을 선택하세요.
2. 반사율과 흡광도 모델에는 Dark와 White가 필요합니다. 직접 지정한 파일이나 장비에서 선택한 기준을 우선 사용하며 두 칸이 비어 있으면 번들에 포함된 기준을 사용합니다. `Bundle Params`를 켜면 번들의 검출 설정을 적용합니다. 끄면 AIO에 입력한 임계값과 최소 박스 크기를 사용합니다.
3. **장비 설정 · 촬영 진단**에서 **테스트 원본 저장**을 켜고 **설정 적용 테스트**를 실행하면 완료된 GigE 촬영을 `output/raw/<세션>`에 보관합니다. 기본값은 저장 꺼짐입니다. 연속 미리보기는 저장하지 않습니다.
4. **추론 테스트**에서 저장한 세션 또는 spectral-runtime 원본 세션 폴더를 선택합니다. 픽셀 모델은 처음 256라인까지, RAW 객체 모델은 세션 전체를 분석합니다. 결과 창에서 객체·픽셀 오버레이, 모델 입력 RGB, 클래스 맵을 볼 수 있습니다. `output/inference-tests/<입력 방식>/<실행 폴더>`에 검사 정보와 결과 요약(`summary.json`), 객체 기록(`events.jsonl`), 이미지와 맵을 저장합니다. 재생 테스트는 PLC와 외부 전송을 사용하지 않습니다.
5. 실시간 사용 시 **연결 및 추론 설정 적용** 후 모니터링에서 **추론 스트리밍**을 시작합니다. 초분광 PLC 보정의 초기 설정은 모의 계산입니다. 학습 입력과 카메라 밴드 수, Reference 크기 또는 촬영 조건 불일치 시 설정과 로그를 확인하세요. 기준이 바뀌었으면 **Reference 관리**에서 해당 장비와 설정에 맞는 쌍을 다시 지정합니다.

### RAW 객체 모델과 판정 보정

- **경로 선택**에서 신뢰하는 객체 모델을 선택합니다. 예를 들어 `sort.pkl` 옆에 `sort.replay.json`이 있으면 RAW 객체 추론을 사용합니다. 두 파일은 함께 관리하세요. 기존 픽셀 모델은 원래 방식으로 동작합니다. 추론 경로는 선택한 모델 하나에 따라 결정됩니다.
- 프로필(`foreground-replay.v1`)에서 검출 기준, 최소 면적, 대표 스펙트럼 방식을 읽습니다. `mid-intensity` 방식은 100밴드 12비트 RAW용입니다. 객체 모델에는 기존 픽셀 임계값과 최소 박스 설정을 적용하지 않습니다.
- **객체 판정 보정**에서 프로필과 보정값을 확인합니다. Runtime과 같은 조건을 충족하는 RAW 다중 클래스 선형 SVM에서 원래 판정, 변경할 판정, 보호 클래스, 전환·보호 마진, 클래스별 가중치와 최소 점수를 조절할 수 있습니다. 가중치 차이와 두 마진 조건을 통과한 경우에만 판정을 변경합니다. 배경과 최소 점수 미달은 `Unknown`으로 표시하며 실시간 통계의 Others에 포함하고 PLC 대상에서 제외합니다.
- 모델이 `<프로젝트>/models`에 있으면 `<프로젝트>/.runtime-decision-tuning/<모델 SHA-256>.json`을 읽습니다. 그 외에는 모델이 있는 폴더 아래에서 해당 디렉터리를 찾습니다. **AIO에 저장**은 해당 모델의 보정만 AIO 설정에 저장하고 다음 테스트 또는 스트리밍부터 적용합니다. **Runtime 설정 사용**은 이 모델의 AIO 보정만 삭제합니다. Runtime에 저장된 값이 없으면 보정이 꺼집니다.
- **추론 테스트**는 전체 RAW에서 객체를 추출해 각 객체의 대표 스펙트럼을 한 번씩 분류합니다. `events.jsonl`에 원본 좌표(`bbox`, `frame_range`)와 영상 내부 좌표(`bbox_window`, `frame_range_window`)를 함께 기록합니다. 보정을 켜면 `classification`에 원래 판정과 변경 사유가 포함됩니다.
- 프로필의 `live_enabled`가 true일 때 **연결 및 추론 설정 적용 → 모니터링 → 추론 스트리밍**을 사용합니다. **전체 시작**은 기존 미리보기 동작을 유지합니다. 시작할 때 첫 32라인은 벨트를 비워 두세요. 빈 라인 4개가 이어지면 앞 구간의 물체를 확정합니다. 한 구간이 256라인을 넘으면 제외하고, 수동 중지 시 미완성 물체는 폐기합니다. 재생 전용 모델은 **추론 테스트**에서 사용합니다.

장비 없이 AIO 프로젝트 폴더에서 다음 명령으로 확인할 수 있습니다.

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest -q test/test_specim_inference.py test/test_specim_objects.py test/test_specim_references.py
```

### 초분광 PLC 좌표 및 분사 타이밍 보정

**카메라 제어 → 초분광 추론 모델 → PLC 좌표 · 분사 보정**에서 설정합니다. 초분광 직접 연결 모드의 실시간 추론에 적용됩니다. Breeze는 기존 경로를 사용합니다.

1. 스트리밍을 정지하고 모델, 통신 방식, 장비를 확인합니다. 기본값은 **모의 계산**입니다. 보정 창과 저장 세션의 추론 테스트에서는 PLC 비트를 쓰지 않습니다.
2. 센서 반전 전 좌표로 소형 시작 X, 제외 구간 양 끝, 최소 물체 폭을 입력합니다. 센서 폭 640 px일 때 초기값은 각각 405, 420~428, 15 px입니다. 1024 px로 환산하면 648, 672~685, 24 px입니다. 경계 왼쪽은 대형, 경계부터는 소형입니다. 제외 구간 양 끝을 포함해 그 안에 중심이 있거나 폭이 최소값보다 작으면 건너뜁니다.
3. **모의 계산**에서 막대를 클릭하거나 화면 X를 입력해 반전을 반영한 센서 X, 재질·크기 주소와 남은 시간을 확인합니다. 기존 XGT 재질·크기 비트 조합을 사용합니다. PET는 양쪽 모두 코드에 P097로 등록되어 있으나 주소표 주석에는 미사용으로 기재되어 있어 현장 PLC 프로그램과 대조해야 합니다.
4. **대형**은 물체 중심 라인을 PC에서 받은 시각을 기준으로 합니다. 대형 이동 시간에서 현재까지의 경과 시간과 밸브 선행 시간을 뺍니다. 예를 들어 이동 1,000 ms, 경과 400 ms, 선행 50 ms이면 550 ms 뒤 신호를 예약합니다. PC 수신 시각과 실제 노출 시각의 차이도 실측에 반영하세요. 거리 40 cm와 속도 40 cm/s는 계산용 초기값입니다. 계산 결과인 이동 시간이 저장되며 속도 변경 시 재보정해야 합니다.
5. **소형**은 중심 라인 수신부터 RGB 통과까지 걸리는 시간과 허용 오차를 지정합니다. RGB 카메라도 가동해야 합니다. 통과 신호가 오면 허용 범위에서 예상 시각이 가장 가까운 물체 하나만 사용합니다. 신호가 없으면 분사하지 않습니다.
6. 모의 계산 상태에서 **보정값 저장** 후 **추론 스트리밍**으로 로그의 센서 X, 라인, 경과 시간과 남은 시간을 확인합니다. 장비별 보정값은 모델, 통신 방식과 MAC 주소 또는 일련번호로 구분합니다. 실제 출력을 쓰려면 현장 실측 및 주소 확인 후 **추론 스트리밍에서 실제 PLC 출력 사용**을 선택하고 저장을 확인합니다. 다음 추론 스트리밍부터 적용됩니다.

유효 시간을 넘긴 결과, 이미 목표 시각이 지난 결과, 중복 객체는 새로 예약하지 않습니다. 예약 시각보다 50 ms 넘게 늦었거나 같은 비트가 아직 켜져 있으면 해당 신호를 건너뜁니다. 정지, 라인 누락, 수신 시각 이상, 장비 정보 불일치, PLC 통신 실패 시 예약을 취소합니다. 원인을 해결한 뒤 추론 스트리밍을 다시 시작하세요. 통신 장애 시 PC가 비트 해제를 확인할 수 없으므로 현장 PLC의 펄스 종료 조건도 확인하세요.

장비 없이 `python -m pytest -q test/test_specim_plc.py`로 좌표, 지연 계산, 통과 신호와 출력 취소를 검사할 수 있습니다.

## 10. 로그 및 장애 대응

- UI 로그는 `Logger` 콜백으로 로그 탭에 실시간 반영됩니다.
- 크래시 로그는 `log/` 폴더에 생성됩니다.
- 빈 크래시 로그 파일은 종료 시 자동 정리됩니다.

## 11. 현재 코드 기준 참고사항

- `setting_page.py`는 현재 메인 윈도우에서 주석 처리 상태입니다.
- 일부 버튼 기능은 UI만 구현되어 있고 TODO 상태입니다.
- 예: 스냅샷 저장, 녹화 저장, 로그 저장 실제 파일 저장 로직
- `run_app.bat`는 특정 절대경로를 가리키므로 로컬 환경에 맞게 수정이 필요합니다.

## 12. 트러블슈팅

### 12-1. AI 모델 로드 실패

- 확인: `src/AI/model/best.engine` 경로 존재 여부
- 증상: 모니터링 UI는 열리지만 AI 감지가 동작하지 않음

### 12-2. Basler 카메라 연결 실패

- 코드상 OpenCV 카메라로 폴백 시도
- 장비 환경에서는 pypylon 드라이버와 카메라 인식 상태를 먼저 점검

### 12-3. 초분광 이벤트 미수신

- `HOST`/포트/워크플로우 경로 점검
- 런타임 서버가 실제로 `COMMAND/EVENT/DATA_STREAM` 포트를 열고 있는지 확인

### 12-4. PLC 비트 출력 안됨

- `XGTTester` IP/Port 확인
- 장비 네트워크 라우팅 및 방화벽 확인

---

필요하면 다음 단계로 `README`에 실제 현장 스크린샷(캡처 이미지) 섹션까지 추가해서 운영 매뉴얼 형태로 확장할 수 있습니다.
