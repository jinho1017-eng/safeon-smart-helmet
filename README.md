# SafeOn · 스마트 안전모 현장 관제

ESP32 센서 안전모의 **착용 여부, 충격, 충격 후 움직임 없음**을 Bluetooth로 받아 웹 화면에서 관제하는 캡스톤 작품입니다.

![관제 대시보드](docs/screenshots/dashboard.png)

## 제작한 안전모

| 센서 안전모 2대 | 안전모 내부 |
| --- | --- |
| ![센서 안전모 2대](docs/photos/helmets.png) | ![안전모 내부](docs/photos/helmet-inside.png) |

## 담당 역할

- **기간**: 2026.09 ~ 2026.12
- **참여 인원**: 3명

**웹 개발과 ESP32 연결**을 담당했습니다.

- **웹 관제 화면**: 안전모 상태 목록, 현장 도면, 장치 상세, 긴급 알림 화면
- **ESP32 ↔ 웹 연동**: Bluetooth로 받은 센서 데이터를 서버를 거쳐 화면에 실시간 표시

## 주요 기능

- **착용 판정**: 안전모 안쪽 거리 센서로 착용·미착용 구분
- **충격 감지**: 합성 가속도 6 g 이상이면 충격, 이후 10초 이상 움직임이 없으면 위험 단계
- **현장 관제**: 3개 층 도면과 상태 목록, 긴급 알림, 구역별 CCTV 화면
- **사고 대응 기록**: 인지 확인, 조치 기록, 해제 사유 저장, CSV 내보내기
- **장애 대응**: 수신이 끊기면 측정값을 비우고, 알 수 없는 상태를 정상으로 표시하지 않음

## 시스템 구성

```mermaid
flowchart LR
  subgraph Helmet[안전모 2대]
    T[VL53L0X 거리 센서] --> E[ESP32]
    A[ADXL345 가속도 센서] --> E
  end
  E -- Bluetooth SPP / JSON --> S[FastAPI 서버<br>판정 로직]
  S --> D[(SQLite)]
  S -- SSE --> W[웹 관제 화면<br>HTML·CSS·JS]
```

| 구분 | 사용 기술 |
| --- | --- |
| 펌웨어 | Arduino(C++), ESP32, FreeRTOS, Bluetooth Classic SPP |
| 서버 | Python, FastAPI, pyserial, SQLite |
| 화면 | HTML, CSS, JavaScript (프레임워크 없음) |

## 판정 기준 (초기값)

| 판정 | 조건 |
| --- | --- |
| 착용 | 거리 40~100 mm가 1초 유지 |
| 미착용 | 거리 150 mm 이상이 1초 유지 |
| 충격 | 합성 가속도 6 g 이상 |
| 충격 후 움직임 없음 | 충격 2초 뒤부터 가속도 변화 0.08 g 이하가 10초 연속 |
| 연결 끊김 | 3초 이상 데이터 없음 |

## 설계에서 신경 쓴 점

- **짧은 충격을 놓치지 않기:** 가속도는 200 Hz로 읽고, 약 0.1초 간격으로 구간 최댓값을 보냅니다.
- **잘못된 '움직임 없음' 막기:** 데이터가 비거나 센서 오류가 난 구간은 정지 시간에 넣지 않습니다.
- **모르는 상태를 정상으로 보이지 않기:** 수신이 끊기면 측정값을 비웁니다.

## 배선

| 항목 | 연결 |
| --- | --- |
| I2C (두 센서 공용) | SDA → GPIO 21, SCL → GPIO 22 |
| 센서 전원 | 3.3 V |
| ADXL345 설정 핀 | CS → 3.3 V, SDO → GND |
| ESP32 전원 | 5 V 보조배터리 (USB) |

## 화면

| 현장 도면 | 장치 상세 |
| --- | --- |
| ![현장 도면](docs/screenshots/floor-map.png) | ![장치 상세](docs/screenshots/device.png) |

> 화면은 안전모를 연결하지 않은 상태에서 캡처했습니다.

## 실행 방법

Windows 10/11, Python 3.10 이상이 필요합니다. 처음 실행할 때는 패키지 설치를 위해 인터넷이 필요합니다.

1. 저장소를 내려받습니다: `git clone https://github.com/jinho1017-eng/safeon-smart-helmet.git`
2. `안전모_관리.bat` 실행 후 `1` 선택
3. 브라우저에서 `http://127.0.0.1:8877` 확인
4. 실물 장치가 있으면 `firmware/`의 스케치를 업로드하고, Windows에서 페어링한 뒤 설정 화면에서 COM 포트 선택

펌웨어 업로드 방법은 [firmware/README.md](Helmet_Monitor/firmware/README.md)에 있습니다.

## 폴더 구조

```text
├─ 안전모_관리.bat      실행 메뉴
├─ docs/               사진, 스크린샷
└─ Helmet_Monitor/
   ├─ server.py        FastAPI 서버
   ├─ monitor.py       착용·충격 판정, 저장
   ├─ fleet.py         여러 장치 상태 관리
   ├─ web/             관제 화면
   ├─ firmware/        ESP32 스케치
   └─ tests/           단위·API 테스트
```

## 테스트

`안전모_관리.bat`를 한 번 실행해 `.venv`가 만들어진 뒤에 실행합니다.

```powershell
cd Helmet_Monitor
.venv\Scripts\python.exe -m unittest discover -s tests
```

## 구현 범위와 한계

- 실제 센서 장치는 2대(H-001, H-002)이며, 나머지 22개(H-003~H-024)는 도면을 채우는 **시연용 고정 항목**입니다.
- CCTV 화면은 실제 카메라가 아닌 **시연용 영상**입니다.
- 도면 위 위치는 사람이 지정한 것으로, GPS나 실내 측위가 아닙니다.
- 로그인, 원격 접속은 구현하지 않은 로컬 전용 시제품입니다.
- 판정 기준은 초기값이며 현장 적용 전 보정이 필요합니다.

## 향후 개선

- 상황별 가속도 데이터를 수집해 기준값 방식의 미감지·오경보를 측정하고, 분류 모델과 비교
