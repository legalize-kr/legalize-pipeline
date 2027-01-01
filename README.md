# legalize-pipeline

한국 법령 및 판례 데이터를 수집·변환·검증하는 파이프라인입니다.

> 이 저장소는 [`legalize-kr/legalize-kr`](https://github.com/legalize-kr/legalize-kr)(법령 데이터), [`legalize-kr/precedent-kr`](https://github.com/legalize-kr/precedent-kr)(판례 데이터), [`legalize-kr/legalize-web`](https://github.com/legalize-kr/legalize-web)(웹사이트), [`legalize-kr/compiler`](https://github.com/legalize-kr/compiler)(법령 컴파일러, Rust)와 함께 사용됩니다.

## 패키지 구조

| 패키지 | 설명 |
|--------|------|
| `core/` | 공유 인프라 (HTTP, 스로틀, 원자적 I/O, 카운터) |
| `laws/` | 법령 수집·변환·검증 파이프라인 |
| `precedents/` | 판례 수집 파이프라인 |
| `images/` | 법령 이미지 추출·다운로드 파이프라인 |

자세한 사용법은 각 패키지의 README를 참조하세요.

## 빠른 시작

### 1. 설정

```bash
pip install -r requirements.txt
```

환경 변수 `LAW_OC`에 [국가법령정보센터 OpenAPI](https://open.law.go.kr) 키를 설정합니다:

```bash
export LAW_OC=your-openapi-key
```

또는 `.env` 파일을 생성합니다:

```
LAW_OC=your-openapi-key
```

### 2. 법령 파이프라인

#### 전체 import (최초)

```bash
# 모든 법령
python -m laws.import_laws

# 특정 유형만 (예: 법률)
python -m laws.import_laws --law-type 법률

# 미리보기
python -m laws.import_laws --limit 10 --dry-run

# CSV 파일에서 (API 키 없이)
python -m laws.import_laws --csv /path/to/법령검색목록.csv
```

#### 캐시 수집 (병렬)

```bash
# 모든 현행 법령 + 명시 seed 법령의 상세 XML/개정 이력 캐시
python -m laws.fetch_cache --refresh-history --history-name-file laws/data/history_seed_names.txt

# 워커 수 조절
python -m laws.fetch_cache --refresh-history --history-name-file laws/data/history_seed_names.txt --workers 10

# 테스트 (10건)
python -m laws.fetch_cache --limit 10
```

#### 캐시에서 import (오프라인)

```bash
# API 호출 없이 캐시 사용
python -m laws.import_laws --from-cache
```

#### 증분 업데이트 (일일)

```bash
# 일일 워크플로와 동일한 수집 및 대조
python -m laws.update --days 14 --check-full-list --backfill-missing-from-cache

# 최근 30일의 검색 결과에서 시작하는 부분 수집
python -m laws.update --days 30
```

일일 실행은 최근 공포 검색 외에 `lsHistory` 전체 목록을 읽고 현재 브랜치의 `법령MST`와 대조합니다.
현행, 시행 예정, 정기 갱신을 시작한 2026-04-01 이후 공포분과 늦게 등록된 판본을 확인합니다.
새 법령명으로 발견한 과거 판본도 함께 수집합니다. 이미 발행한 법령명에 연결되는 초기 미수록 과거 판본은 실행 요약에 표시합니다.
시행일이 여러 개인 같은 공포는 한 번만 반영하고, 본문의 시행일은 상세 XML을 따릅니다.
공동부령은 목록의 부령명과 공포번호를 짝지어 상세 XML의 기본정보 및 공동부령정보와 모두 대조합니다.
순서가 다르거나 마지막에 두 항목이 함께 비어 있어도 같은 조합이면 기본정보의 공포번호로 정렬합니다. 연혁 목록의 원문은 그대로 보존합니다.
목록에 있는 판본을 처음 발행할 때는 캐시가 있어도 일련번호로 상세 XML을 다시 받습니다.
목록과 대조하고 Markdown 변환에 성공한 뒤에만 캐시를 갱신합니다. 기존 XML이 다르면 `superseded/laws/{MST}/{SHA-256}.xml`에 보존합니다.
최근 공포분은 일련번호별 커밋의 본문과 캐시를 대조합니다. 캐시가 없거나 본문이 다르면 원문을 다시 받고, 같은 커밋의 본문을 재현하는 경우에만 캐시를 복구합니다.
다른 환경에서 먼저 발행한 판본은 본문 대조가 끝난 뒤 법령명별 연혁 캐시에서 누락된 일련번호도 복구합니다.
재현되지 않는 판본은 Git 이력과 캐시를 유지하고 실행 요약에 표시합니다.
목록이 불완전하거나 반영해야 할 일련번호가 Git 이력에 없으면 발행을 중단합니다.

법령 `main`은 각 법령에서 가장 최근에 공포된 판본을 가리킵니다. Markdown 상단 YAML의 `공포일자`와 `시행일자`는 원천이 제공하는 별도 날짜이며, 시행 예정 개정도 공포 시점에 수록합니다.
현재 판본보다 오래된 미수록 판본이 발견되면 갱신을 중단합니다.
캐시에 보존된 판본은 아래의 전체 재빌드에서 공포일 순서에 맞춰 추가합니다.
법령 수록 감사와 판례 import의 중복 확인은 현재 브랜치의 정확한 원천 일련번호를 사용합니다. 보존 브랜치는 이전 판본 복구에 사용할 수 있습니다.

#### 메타데이터 재생성

```bash
# kr/ 스캔 → metadata.json + stats.json
python -m laws.generate_metadata
```

#### 검증

```bash
# YAML frontmatter, Unicode, 정합성 검증
python -m laws.validate
```

#### Git 히스토리 재구성

기존 결과 저장소와 분리한 경로에서 실행하고, 발행 전에 현행 파일과 판본 이력을 비교합니다.

```bash
# 미리보기
python -m laws.rebuild --infra-date "2026-03-30T12:00:00+09:00" --dry-run

# 실행 (~3시간)
python -m laws.rebuild --infra-date "2026-03-30T12:00:00+09:00"
```

### 3. 판례 파이프라인

#### 판례 수집

```bash
# 전체 판례 수집
python -m precedents.fetch_cache

# 이전 목록 재사용
python -m precedents.fetch_cache --skip-list

# 캐시된 상세 XML 전체 재조회 (기존 XML은 superseded/ 아래 보존)
python -m precedents.fetch_cache --refresh

# 미제공으로 기록된 일련번호 전체 재확인 (복구된 건은 _no_result_ids.txt에서 제거)
python -m precedents.fetch_cache --recheck-no-result

# 테스트 (100건)
python -m precedents.fetch_cache --limit 100

# 워커 수 조절
python -m precedents.fetch_cache --workers 3
```

#### 판례 주간 갱신 (토요일 11:00 KST)

```bash
python -m precedents.update --days 730 --id-overlap 2000 --id-probe-horizon 500 --workers 20 --check-full-list --refresh-recent
```

`daily-precedent-update.yml` 워크플로우는 러너 부하가 가장 적은 **매주 토요일 11:00 KST(`0 2 * * 6`)**에 실행됩니다.
기본 조회 기간은 730일(2년)로, 선고 후 6개월에서 1년 이상 지나 사건명·판시사항·판결요지·본문 등이 정정되거나 보강된 판례도 재조회합니다.
최근 선고일과 일련번호 범위 밖의 판례도 전체 목록과 HEAD의 본문 일련번호를 대조해 찾습니다.
상세 조회는 `--workers`(기본 20)로 묶음 단위 병렬 수행하며, 변환과 커밋은 선고일자·일련번호 순서로 진행합니다.
원천이 일치하는 판례가 없다고 명시한 경우에는 미제공 건수에 포함합니다.
최근 선고분은 매번, 미수록 상태인 과거 미제공 건은 일련번호에 따라 31일에 한 번씩 다시 확인합니다.
원천 목록과 Git 양쪽에 수록됐지만 캐시에 미제공으로 남은 판례는 매번 일련번호로 다시 조회합니다.
최근 선고 범위 밖에서는 원문과 일련번호를 확인한 뒤 캐시만 복구하고 기존 Git 본문은 유지합니다.
상세 XML이 복구됐다면 이전 미제공 기록이 있어도 수록합니다. 잘못된 응답이나 수록 누락은 실행 실패로 처리합니다.
이미 수록한 판례는 공식 원문을 다시 조회한 경우에만 갱신합니다. 일련번호 탐색 중 발견한 과거 캐시로 최신 본문을 덮어쓰지 않습니다.

2년 이전의 전체 판례 정정분까지 다시 확인하려면 수동 실행의 `refresh_all`(CLI: `--check-full-list --refresh-all`)을,
미제공 표시된 전체 일련번호를 순환일 전에 일괄 재확인하려면 `recheck_no_result`(CLI: `--check-full-list --recheck-no-result`)를 사용합니다.
`refresh_all`은 기본 `LAW_API_DAILY_BUDGET=300000` 한도의 70%(210,000건) 안에서 기수록·유효 목록 약 12.6만 건을 재조회하며,
`recheck_no_result`를 함께 켜면 미제공 약 5.1만 건까지 포함해 약 17.7만 건을 재확인합니다.
`daily-cache-refresh.yml`에서도 수동 입력 `precedents_only`, `refresh_precedents`, `recheck_precedent_no_result`로 판례 캐시만 단독 재조회할 수 있습니다.

원문 제공이 확인된 판례는 수동 실행의 `retry_ids`에 일련번호를 쉼표로 구분해 입력하면 순환일 전에 재조회합니다.
CLI에서는 `--check-full-list --retry-ids 619277,619279`를 사용합니다.
지정한 번호가 전체 목록에 없거나 갱신 후 HEAD에서 확인되지 않으면 발행을 중단합니다. 비워 두면 기존 순환 일정을 따릅니다.

### 4. 이미지 파이프라인

```bash
# 이미지 추출
python -m images extract

# 이미지 다운로드
python -m images download

# 리포트 생성
python -m images report

# 자세한 내용은 images/README.md 참조
```

## 캐시 구조

```
LEGALIZE-KR-WORKSPACE-ROOT/
  legalize-pipeline/              # 이 저장소
  legalize-kr/
    kr/{법령명}/                  # 법령 Markdown 파일
    metadata.json                 # 법령 인덱스 (자동 생성)
    stats.json                    # 통계 (자동 생성)
  precedent-kr/                   # 판례 Markdown 저장소
  admrule-kr/                     # 행정규칙 Markdown 저장소
  ordinance-kr/                   # 자치법규 Markdown 저장소
  legalize-web/                   # 웹사이트 저장소
  .cache/
    detail/{MST}.xml              # 법령 상세 API XML
    history/{법령명}.json         # 법령 개정 이력
    laws_initial_history_only.json  # 최초 대조 시 남아 있던 과거 법령 일련번호
    precedent/{판례일련번호}.xml  # 판례 상세 API XML
    precedent/superseded/{판례일련번호}/  # 원문 갱신 전 XML
    admrule/{행정규칙일련번호}.xml  # 행정규칙 연혁 상세 XML
    admrule/superseded/{일련번호}/  # ID 정정 또는 캐시 복구 전 XML
    ordinance/{자치법규ID}.xml          # 기존 현행 자치법규 상세 XML
    ordinance/history/{자치법규일련번호}.xml  # 자치법규 연혁 상세 XML
    ordinance/ordinance_history_entries.json  # nw=2 전체 연혁 목록
    ordinance/initial_history_only.json  # 최초 대조 시 남아 있던 과거 자치법규 일련번호
    ordinance/superseded/{MST}/        # ID, 공포일, 개정 구분 정정 전 XML
    ordinance/unresolved_history.json  # 검증된 원천 CDATA 오류와 마지막 확인 시각
    ordinance/_no_result_serials.txt    # 상세 조회에서 부재로 기록한 연혁 일련번호
    images/                       # 이미지 캐시
    .checkpoint.json              # 법령 처리 상태
    .failed_msts.json             # 법령 실패 ledger
```

> **참고**: `WORKSPACE_ROOT`는 메타 워크스페이스 루트입니다. 법령 저장소는
> 기본적으로 `WORKSPACE_ROOT/legalize-kr`, 공유 캐시는 `WORKSPACE_ROOT/.cache`를
> 사용합니다. CI에서는 `LEGALIZE_CACHE_DIR` secret으로 주입된 영속 캐시 경로를
> `WORKSPACE_ROOT/.cache`에 심볼릭 링크합니다.

두 `initial_history_only.json` 파일은 전체 목록을 처음 대조할 때 한 번 생성하고 갱신하지 않습니다.
이 파일이 있어야 최초 대조 이후에 뒤늦게 등록된 오래된 판본을 기존 미수록 이력과 구분할 수 있습니다.
영속 캐시를 이전할 때 함께 보존하세요. 파일을 잃으면 다음 실행 시점에 기준 목록이 다시 만들어집니다.

## 기존 캐시 압축 파일

캐시 압축 파일의 주간 배포를 중단했습니다.
공유 캐시는 [Daily Cache Refresh](.github/workflows/daily-cache-refresh.yml)가 매일 갱신합니다.
이전에 배포한 `cache-YYYYMMDD.tar.zst.part*` 분할 압축 파일은 [릴리스 페이지](https://github.com/legalize-kr/legalize-pipeline/releases)에서 내려받을 수 있습니다.

```bash
# 메타 워크스페이스 루트에서 모든 part 파일을 받은 뒤
cat cache-YYYYMMDD.tar.zst.part* | zstd -d --long=27 -T0 | tar -xf -
# .cache/detail, .cache/history, .cache/precedent, .cache/admrule, .cache/ordinance, .cache/images가 생성됩니다
```

그 후 이 저장소를 체크아웃:

```bash
git clone https://github.com/legalize-kr/legalize-pipeline.git legalize-pipeline
```

## Markdown 변환 규칙

법령 상세 API XML은 다음과 같은 계층 구조를 가집니다:

```
<법령>
  ├── 메타데이터
  ├── 조문단위[]
  │   ├── 조문번호, 제목, 내용
  │   └── 항[]
  │       ├── 항번호, 항내용
  │       └── 호[]
  │           ├── 호번호, 호내용
  │           └── 목[] (하위 구조 없음)
  └── 부칙단위[]
```

Markdown 변환 규칙:

| 구조 | Markdown | 비고 |
|------|----------|------|
| 편/장/절/관 | `#` ~ `####` | 자동 감지 |
| 조 | `##### 제N조 (제목)` | 항상 h5 |
| 항 | `**N** 내용` | 원문자 제거 후 볼드 |
| 호 | `  N. 내용` (2칸) | 순서목록 방지 |
| 목 | `    가. 내용` (4칸) | 순서목록 방지 |
| 부칙 | `## 부칙` | 별도 섹션 |

### 텍스트 정규화

- **가운뎃점**: `·` (U+00B7), `・` (U+30FB), `･` (U+FF65) → `ㆍ` (U+318D)
- **공포일자**: `YYYYMMDD` → `YYYY-MM-DD`
- **공백**: 연속 공백·탭 → 단일 공백

## 중복 방지

같은 법령이 여러 번 처리되는 것을 방지합니다:

- **Git grep**: `git log --grep=법령MST:{id}` 검사
- **Checkpoint**: `.cache/.checkpoint.json` 추적
- **Update 모드**: checkpoint만 사용

## 병렬 처리

- Thread-safe throttle로 API rate limit 관리 (기본 0.2초 간격)
- 기본 5개 워커로 병렬 다운로드
- Atomic write (tempfile → rename)로 파일 안전성 보장
- 실패 재시도는 지수 백오프 (2, 4, 8초…)
- XML 요청에 HTTP 200 HTML 점검 페이지가 반환되어도 같은 백오프로 재시도합니다.
  재시도 후에도 복구되지 않으면 `HTML instead of XML (possible service maintenance)` 오류로
  수집을 실패 처리하며, 점검 페이지를 정상 데이터나 무결과 응답으로 저장하지 않습니다.
  일일 워크플로우 5개는 이전 실행의 성공 여부와 관계없이 다음 날 같은 예약 시각에
  다시 실행됩니다. 이는 24시간 동안 실행 중인 작업을 유지하는 방식이 아니며,
  실제 시작 시각은 GitHub 예약 지연과 공유 캐시 작업 대기열에 따라 늦어질 수 있습니다.
- 공유 캐시의 요청 기록을 읽는 5개 워크플로는 같은 일일 요청 예산(`LAW_API_DAILY_BUDGET=300000`)을 적용합니다.
  사전 검사에서 예산의 30%를 여유분으로 남깁니다. 이 값은 프로젝트 내부 기준입니다.
  행정규칙 전체 캐시 갱신은 연혁과 현행 목록의 첫 페이지에서 각각 남은 페이지 수를 확인합니다.
  상세 수집 전에는 캐시 누락, 미발행, 재조회 대상의 일련번호를 중복 없이 셉니다. 현행 전체 재검증을 요청한 경우에만 현행 목록 전체를 더합니다.
  실제 요청을 보내기 직전에 남은 예산을 다시 확인하며, XML 파싱 오류나 연결 실패로 재시도할 때도 매번 기록합니다.
- `Daily Cache Refresh`에서 판례, 행정규칙, 자치법규 수집 명령이 당일 잔여 호출량 부족으로 중단되면
  다른 수집 단계를 먼저 마칩니다. 한 번에 필요한 호출량이 새 하루의 예산 안에 들고 실행 환경의 자정까지
  8시간 이내이면 공유 캐시의 실행 순서를 유지한 채 기다립니다. 자정 뒤 해당 명령만 같은 옵션으로 한 번 더 실행해
  목록 첫 페이지부터 다시 확인합니다. 이때 다른 공유 캐시 작업도 대기합니다.
  작업 시간 제한은 기존 수집 시간 10시간과 대기 시간 8시간을 합해 18시간입니다.
  작업 요약에는 최초 결과와 재시도 결과를 따로 남깁니다. 복구하지 못한 실패, 일반 오류 및 하루 예산을
  넘는 단일 요청 묶음은 실패로 보고합니다. 로컬 명령은 자동으로 대기하지 않습니다.

## 환경 설정

```bash
# 필수
LAW_OC=your-openapi-key

# 선택사항
WORKSPACE_ROOT=/path/to/LEGALIZE-KR-WORKSPACE-ROOT
LEGALIZE_CACHE_DIR=/path/to/cache
LEGALIZE_KR_REPO=/path/to/legalize-kr
PRECEDENT_KR_REPO=/path/to/precedent-kr
ADMRULE_KR_REPO=/path/to/admrule-kr
ORDINANCE_KR_REPO=/path/to/ordinance-kr
```

## CI/CD

### daily-laws-update.yml (매일 19:00 KST)

1. 저장소 체크아웃
2. `python -m laws.update --days 14 --check-full-list --backfill-missing-from-cache` 실행
3. `python -m laws.validate`, 캐시와 본문 대조, 연혁과 Git 대조, 신규 오류 확인
4. 변경사항 자동 push

## API

- **데이터 소스**: [국가법령정보센터 OpenAPI](https://open.law.go.kr)
- **인증**: `LAW_OC` 환경변수
- **Rate limit**: 기본 0.2초 간격 (thread-safe 스로틀)

## 주의사항

- 6개 MST는 파싱 불가능 (GitHub Issues 참조)
- 2개 MST는 메타데이터 누락 (GitHub Issues 참조)
- `소관부처` 필드는 항상 YAML 리스트 형식
- **판례 긴 파일명 capping**: 형사 병합/분리 판결은 `사건번호` 한 필드에 수십~수백 개 사건번호를 쉼표로 나열하는 경우가 있어, 그대로 파일명으로 쓰면 macOS APFS의 `NAME_MAX=255 bytes` 제한을 초과해 `git checkout`이 실패한다. `precedents/converter.py`의 `cap_filename_bytes`가 파일명 stem을 UTF-8 기준 180바이트로 cap하고, 잘린 경우 `_{판례일련번호}`를 접미사로 붙여 고유성을 보존한다. `compiler-for-precedent`(Rust 재구현)도 동일한 로직을 갖는다.

## 자치법규 업데이트 실패 처리

`python -m ordinances.fetch_cache --history --published-repo ../ordinance-kr`은 새로 조회한 전체 연혁에서 과거 판본의 원천 오류를 확인합니다.
발행 이력은 전체 체크아웃의 HEAD를 읽으며 기본 경로는 `ORDINANCE_KR_REPO`입니다.
상세 조회가 HTTP 200으로 같은 XHTML 오류 페이지를 연속 두 번 반환하고, 서버가 요청한 판본의 CDATA에서 XML 금지 문자를 보고했을 때만 원천 오류 후보로 분류합니다.
현행·기발행·폐지·발행 보류 판본과 기존 상세 XML은 자동 보류하지 않습니다. 부분 조회와 `--skip-list`, 일일 발행에서도 이 오류는 실패로 처리합니다.

현행 목록과 후속 판본 원문을 확인하고 같은 기관의 다른 법규를 대조합니다. 같은 공포일의 대조군이 없으면 같은 종류에서 공포일이 가장 가까운 판본을 확인합니다.
현행이나 더 늦은 판본이 없는 단독 연혁과 같은 날 폐지된 판본은 ID 조회의 명시적 부재 응답과 공포일별 연혁 목록을 추가로 확인합니다. 같은 날 폐지된 경우 폐지 원문도 확인합니다.
근거가 부족하거나 응답이 서로 다르면 자동 보류하지 않습니다.

검증된 건은 `unresolved_history.json`에 ID, 일련번호, 사유, 응답 SHA-256과 확인 시각을 기록합니다.
정상 XML을 수정하거나 오류 페이지를 상세 XML, 수집 완료 또는 영구 부재로 저장하지 않습니다.
다음 전체 연혁 조회에서 다시 시도하고, `--max-new-details` 한도 안에서 오래된 재조회 건과 신규 자료를 함께 처리합니다.
복구 시 ID, 일련번호, 공포일, 조문을 검증한 뒤 응답 원본을 그대로 저장하고 재조회 목록에서 해제합니다. 과거 판본의 발행은 별도 재빌드로 처리합니다.

`python -m ordinances.update --days 14 --commit`은 현행과 전체 연혁 목록을 각각 읽고 현재 HEAD의 발령 일련번호와 대조합니다.
동일 일련번호의 두 행에서 조회 시점에 따라 달라지는 `참조데이터구분`만 다르면 한 번 수록하고, 그 밖의 값이 다르면 중단합니다.
폐지와 일괄개정처럼 현행 검색에 없는 발령도 확인합니다. 14일은 최근 공포분을 확인하는 기간입니다.
기존 ID의 새 발령은 기간 밖에서도 수집합니다. 새 ID는 현행, 정기 갱신을 시작한 2026-05-05 이후 발령분,
최초 대조 이후 추가된 연혁을 기준으로 찾고, 해당 ID의 이전 발령부터 순서대로 수록합니다.
종류, 기관, 건수를 제한하거나 `--commit`을 생략한 부분 조회는 전체 수록 검사를 하지 않습니다.
최초 대조 때부터 남아 있던 과거 이력과 이후 뒤늦게 등록된 과거 발령을 구분합니다.
이미 발행된 판본보다 오래된 발령, 같은 날 일련번호가 교체된 후보, 기존 일련번호의 ID나 공포일이 바뀐 경우를 실행 요약에서 구분합니다.
재빌드 검토가 필요한 현행 및 정기 갱신 기간의 일련번호, 원문에 조문과 부칙 내용이 모두 없는 건수도 표시합니다.
보관 브랜치에만 있는 판본은 수집 대상에서 제외하지 않습니다.
처음 게시할 선택 판본은 유효한 XML 캐시가 있어도 공식 원문을 다시 조회합니다.
MST로 조회해도 응답의 법규 ID와 일련번호가 요청과 일치해야 캐시를 저장합니다.

정기 워크플로의 전체 갱신은 `--check-source`를 추가해 검색 목록과 원천 상세를 별도로 대조합니다.
부분 조회에는 이 옵션을 쓸 수 없습니다. 현행 목록에 있는 ID와 일일 수록 대상 판본을 ID별로 나눠
한국 날짜 기준 31일에 한 번씩 점검합니다. 새 수록 대상과 최근 공포, 최근 시행 또는 시행 예정인
타법개정, 타법폐지, 일괄개정 판본은 순환일을 기다리지 않습니다. 시행연도가 `9999`인 값은 예정일로 보지 않습니다.
타법개정과 타법폐지는 같은 기관의 다른 법규에도 영향을 줄 수 있어 해당 기관의 현행 ID도 우선 조회합니다.

- ID로 받은 일련번호를 현행과 연혁 목록의 합집합에서 찾습니다. 이번에 대조하지 못한 대상 판본은 일련번호로 조회합니다.
  목록에 있는 일련번호의 상세 대조는 일일 발행과 같은 기준으로 HTTP 404를 재시도합니다.
  재시도 후에도 HTTP 오류가 나면 해당 ID, 일련번호와 상태 코드를 기록합니다.
- 같은 일련번호에서 ID, 공포번호, 공포일, 시행일, 개정 구분, 종류, 기관명, 제명이 다르면
  `source_mismatches`에 기록합니다. 숫자로 된 공포번호의 앞자리 0과 제명의 구분점 표기 차이는 비교할 때만 정규화합니다.
- 양쪽 목록에 없는 일련번호는 해당 번호로 다시 조회해 ID와 원본 XML이 모두 일치할 때만 `source_unlisted`에 기록합니다.
  응답이 다르거나 조회가 실패하면 `source_incomplete`로 구분합니다. 발행에 필요한 호출 여유가 부족해 검사를 건너뛴 경우도 표시합니다.
- 로그와 작업 요약에 확인한 ID, 일련번호, 차이가 난 값, 원본 XML의 SHA-256, 조문과 부칙 수를 남깁니다.
  원천 대조는 경고용입니다. 이 조회로 상세 캐시나 발행 대상을 바꾸지 않으며, 수록 누락 및 재빌드 검토 건수와 별도로 셉니다.
  목록에 ID 자체가 없거나 ID 조회로도 찾을 수 없는 과거 판본은 이 검사로 발견할 수 없습니다.

연혁 캐시 `history/{MST}.xml`의 일련번호가 없거나 파일명과 다르면 Python import와 Rust 컴파일러 모두 해당 입력을 거부합니다. 기존 ID 기반 현행 캐시 형식은 유지합니다.
캐시 갱신 시 목록의 ID, 일련번호, 공포일, 개정 구분을 XML과 대조합니다. 일련번호가 같아도 나머지 값이 달라지면 원천을 다시 조회합니다.
목록과 상세 응답이 일치할 때만 갱신하며, 정정 전 XML은 컴파일 대상 밖의 `superseded/{MST}/`에 보존합니다.
같은 발령을 가리키는 이전 ID 파일은 ID가 바뀐 경우 보존 경로로 옮기고, ID가 유지된 경우 함께 갱신합니다.
이미 발행한 일련번호의 Git 이력은 캐시 정정으로 변경되지 않습니다.
수집 오류가 있으면 기존 캐시로 파일을 쓰거나 커밋하지 않고 실패합니다.
이미 HEAD에 반영한 일반 판본은 중복 방지로 건너뜁니다. 같은 일련번호의 원문 정정은 원본 대조와 별도 정정 커밋으로 반영합니다.
변환 오류가 있거나 선택한 판본이 HEAD 이력에 남지 않으면 명령은 실패합니다.
일일 발행에서 HTTP 404는 재시도 후 실패로 처리합니다. 원천이 명시적으로 부재를 응답하고 상세 캐시도 없는 경우만 미제공으로 집계합니다.
다시 상세 캐시를 확보한 판본은 과거 부재 기록이 있어도 HEAD 반영을 검사합니다.
같은 조문 번호가 중복되거나 조문 시작 표기가 연달아 반복되면 `원문오류` 목록과 본문 경고를 추가합니다.
오류 판본은 조문 번호, 가지번호, 조문 여부, 제목, 내용 및 부칙의 날짜, 번호, 내용을 원천 XML의 필드 순서대로 표시합니다.
각 값은 코드 블록에 담으며 공백, 줄바꿈, 중복, 기호를 그대로 보존합니다. XML 표준에 따른 엔티티 해석과 줄바꿈 처리는 적용됩니다.
조문을 합치거나 번호를 고치거나 항을 다른 조문으로 옮기지 않습니다. 원본 XML 캐시도 수정하지 않습니다.
정상 판본의 형식은 유지합니다. Python import, 일일 갱신, Rust 컴파일러의 세 실행 모드에 같은 규칙을 적용합니다.
XML 문법 오류와 판본 식별번호 불일치는 여전히 실패합니다. 오류 표시가 없는 출력으로 대체하지 않습니다.

`ordinances/data/deferred_revisions.yaml`은 이전에 보류한 여섯 판본의 재조회 목록도 제공합니다.
아직 게시하지 않은 목록의 판본은 검색 기간 밖에서도 조회합니다. 중복 조문 원본은 이제 오류 표시와 함께 게시하므로 보류 해시나 만료일이 게시를 차단하지 않습니다.
재조회가 실패하면 기존 캐시로 게시하지 않습니다. 기존 이력에 반영한 동일 판본은 다시 커밋하지 않습니다.

현행 캐시 갱신과 일일 업데이트는 과거에 원문이 없었던 판본도 다시 조회합니다.
전체 연혁 캐시 갱신은 과거 미제공 건과 조문 및 부칙이 모두 비어 있는 판본을 일련번호에 따라 31일로 나눠 새 상세 수집 한도 안에서 다시 확인합니다.
폐지 발령과 부칙만 있는 판본은 본문 재조회 대상에서 제외합니다. 같은 ID와 일련번호의 기존 본문을 빈 응답으로 덮어쓰지 않습니다.
본문이 복구되면 이전 XML을 보존하고, 일일 갱신에서 Git 본문이 여전히 비어 있는 판본을 재빌드 검토 목록에 표시합니다.
일일 갱신의 실행 로그와 GitHub Actions 작업 요약에는 복구 후보별 일련번호, 검사한 연혁 XML 원본의 SHA-256, 조문 수와 부칙 수를 남깁니다.
조문 수에서 장이나 절 등 전문과 내용이 빈 조문을 제외하고, 부칙은 내용이 있는 단위만 셉니다.
캐시 갱신에서 본문을 새로 확보한 경우에도 같은 값을 로그에 남기므로 두 실행에서 확인한 XML을 비교할 수 있습니다.
원천에서 일치하는 상세 XML을 확보한 경우에만 해당 번호를 미제공 목록에서 지웁니다.
이미 발행한 본문보다 오래된 판본은 원문이 복구되어도 일일 발행으로 덮어쓰지 않습니다.
일일 워크플로는 이 명령이 실패하면 게시 단계로 진행하지 않습니다.
오류를 수정하고 다시 실행하면 이미 커밋한 판본은 건너뛰고 남은 판본을 처리합니다.
`python -m ordinances.import_ordinances`도 변환 오류가 있으면 실패 종료합니다.

자치법규 import는 HEAD에 이미 반영한 판본을 파일 쓰기 전에 제외합니다.
과거 판본의 재시도가 최신 본문을 되돌리는 경우 업데이트를 중단합니다.
이 경우 기존 이력을 보존한 별도 저장소에서 개정 순서를 검증한 뒤 복구합니다.
기존 문서의 경로도 충돌 검사에 포함하므로 새 ID가 같은 이름의 기존 문서를 덮어쓰지 않습니다.

현행 캐시 갱신은 목록의 남은 페이지 수와 캐시에 없는 상세 수를 나누어 요청 예산을 검사합니다.
이미 캐시된 상세를 신규 요청으로 계산하지 않으며, 현행 목록도 지정한 워커 수로 수집합니다.
Rust 컴파일러는 이 수집 예산에 관여하지 않으며 기존 캐시 입력 형식을 유지합니다.

자치법규 목록의 공포일자 범위는 공식 API 인자 `ancYd`로 요청합니다.
`prmlYd`는 자치법규 목록에서 무시되어 전체 목록을 반환하므로 사용하지 않습니다.
반환된 항목의 공포일자도 다시 검사합니다. 이 변경은 캐시 XML과 Rust 변환 규약을 바꾸지 않습니다.
명세: https://open.law.go.kr/LSO/openApi/guideResult.do?htmlName=ordinListGuide

폐지 판본의 조문 구조에 오류가 있으면 현행 파일은 삭제하되, 삭제 커밋 본문에 경고와 원문 필드를 보존합니다. 파일이 없는 폐지 판본도 Git 이력에서 원문을 확인할 수 있습니다.

공포일자가 없거나 날짜로 해석할 수 없으면 Python과 Rust는 정렬 및 Git 커밋 날짜에 1970-01-01을 사용합니다. Markdown의 원문 날짜는 수정하지 않습니다. 유효한 1970년 이전 날짜는 실제 날짜 순서로 정렬하고 Git 타임스탬프만 1970-01-01로 보정합니다.
