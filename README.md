# dependency-compat-mcp

사용자가 지정한 두 패키지 또는 패키지와 런타임의 버전 조합이 공식 배포 정보에 명시된 요구 버전 범위를 만족하는지 확인해 답하는 Model Context Protocol(MCP) 서버입니다.

서버는 정확한 두 릴리스, 즉 배포된 두 버전(예: `pypi:django@5.2`와 `runtime:python@3.13.7`)을 비교합니다. 서버는 비교 결과를 `supported` / `unsupported` / `unknown` 중 하나로 표시하고, **판단에 사용한 근거도 함께** 돌려줍니다. 서버는 요청을 처리하는 동안 언어 모델을 호출하지 않습니다. 버전 범위 해석과 비교는 Python 패키지용 `packaging`과 npm 패키지용 `node-semver`가 담당합니다.

공개 서버를 Claude Code에 등록하려면 다음 명령을 실행합니다.

```bash
claude mcp add --transport http dependency-compat \
  https://dependency-compat-mcp-git-769945419767.asia-northeast3.run.app/mcp
```

**쓰기 전에 알아둘 것 세 가지**

- 이 서버가 판정할 수 있는 버전 관계는 [네 종류](#무엇을-물어볼-수-있는가)뿐입니다. 지원하지 않는 관계를 입력하면 외부 자료를 조회하지 않고 `unknown`을 돌려줍니다.
- 이 서버는 직접 연결된 두 대상만 비교하며, 그 대상이 다시 요구하는 하위 의존성까지 따라가지는 않습니다. 프로젝트 전체가 설치되는지는 `uv lock`이나 `npm install` 같은 의존성 해결 명령으로 확인해야 합니다.
- 서버는 호환성 정보를 저장소에 보관하지 않습니다. 판정에 필요한 자료는 요청을 받을 때마다 PyPI, npm, python.org, nodejs.org 같은 공식 출처에서 직접 조회합니다. 그래서 저장소를 갱신하지 않아도 새로 나온 Python·Node.js 릴리스를 바로 인식합니다.

---

## 설치

**요구 사항** — 서버에 연결하는 MCP 클라이언트는 MCP `2026-07-28` 개정판을 지원해야 합니다. 이 서버는 MCP `2026-07-28`만 구현하며, 이전 개정판으로 자동 전환하지 않습니다. 서버를 직접 실행하려면 Python 3.14 이상이 필요합니다. 직접 실행한 서버는 아래 일곱 개 주소에 HTTPS 요청을 보낼 수 있어야 합니다. 서버는 이 목록에 없는 주소로는 요청을 보내지 않습니다.

| 조회 대상                    | 주소                                                  |
| ---------------------------- | ----------------------------------------------------- |
| PyPI 패키지 메타데이터       | `pypi.org`                                            |
| npm 패키지 메타데이터        | `registry.npmjs.org`                                  |
| PyPI wheel의 메타데이터 파일 | `files.pythonhosted.org`                              |
| Python 릴리스 목록과 출시일  | `www.python.org`                                      |
| Python 릴리스별 지원 종료일  | `peps.python.org`                                     |
| Node.js 릴리스 목록과 출시일 | `nodejs.org`                                          |
| Node.js 릴리스별 지원 종료일 | `raw.githubusercontent.com` (`nodejs/Release` 저장소) |

### Claude Code

공개 서버에 연결합니다.

```bash
claude mcp add --transport http dependency-compat \
  https://dependency-compat-mcp-git-769945419767.asia-northeast3.run.app/mcp
```

서버를 직접 실행해서 쓰려면 PyPI에 배포된 패키지를 stdio로 실행합니다. `uvx`가 실행 시점에 패키지를 내려받으므로 저장소를 복제하지 않아도 되고, 서버는 클라이언트와 같은 컴퓨터의 자식 프로세스로 뜹니다.

```bash
claude mcp add dependency-compat -- uvx dependency-compat-mcp
```

### Codex

**제한사항** — Codex는 이 서버가 사용하는 MCP `2026-07-28` 연결 방식을 아직 지원하지 않아 도구 목록을 불러오거나 도구를 호출할 수 없습니다.

### HTTP 서버 직접 호스팅

```bash
uvx dependency-compat-mcp --transport http --host 127.0.0.1 --port 8000
```

저장소를 복제해 실행할 때는 `uv sync` 뒤에 `uv run dependency-compat-mcp --transport http`를 사용합니다.

HTTP 전송은 `POST /mcp` 엔드포인트 하나를 사용합니다. HTTP 서버는 클라이언트별 세션 상태를 저장하지 않으므로, 같은 설정의 서버 인스턴스를 여러 개 실행할 수 있습니다. 서버는 `--host`와 `--port`에 지정한 주소를 기준으로 허용할 HTTP `Host` 및 `Origin` 헤더를 정합니다. 클라이언트와 서버 사이에서 요청을 전달하는 리버스 프록시가 요청 주소를 다른 `Host` 헤더로 보내면 DNS 재바인딩 공격 방어가 해당 요청을 거부합니다. 인터넷에 서버를 공개할 때는 리버스 프록시나 클라우드 서비스에서 HTTPS 암호화(TLS)와 사용자 인증을 구성해야 합니다.

저장소의 `Dockerfile`은 Cloud Run 배포를 위한 이미지입니다. 서버는 Cloud Run이 주입하는 `K_SERVICE`, `K_REVISION`, `K_CONFIGURATION`이 모두 있을 때만 `0.0.0.0`에 바인딩하고, 그렇지 않으면 기본값인 루프백 주소에 바인딩합니다. 그래서 이 이미지를 로컬에서 실행할 때는 바인딩 주소를 직접 지정해야 컨테이너 밖에서 접속할 수 있습니다.

```bash
docker build -t dependency-compat-mcp .
docker run --rm -p 8080:8080 dependency-compat-mcp \
  --transport http --host 0.0.0.0 --port 8080
```

컨테이너를 인터넷에 공개할 때는 `--public-base-url https://<공개 주소>`(또는 환경 변수 `MCP_PUBLIC_BASE_URL`)로 실제 공개 주소를 알려줘야 `Host`와 `Origin` 검증이 그 주소를 기준으로 동작합니다.

---

## 무엇을 물어볼 수 있는가

비교 대상 하나는 `namespace`, `name`, `version`이라는 세 필드로 식별합니다. `namespace`는 대상의 종류를 나타내며 `pypi`, `npm`, `runtime` 중 하나여야 합니다. `name`은 패키지 이름이며, `runtime` 대상에서는 `python` 또는 `node`여야 합니다. PyPI 이름은 PEP 503 규칙으로 정규화하지만, npm 이름은 레지스트리가 대소문자를 구분하므로 적힌 그대로 조회합니다. 소문자 규칙이 생기기 전에 게시된 `JSONStream` 같은 이름도 받으며, 없는 이름은 입력 오류가 아니라 `release_not_found`로 답합니다. `version`에는 버전 범위가 아닌 정확한 버전 하나를 입력해야 합니다. `runtime` 대상은 `python 3.13.7`, `node 22.11.0`처럼 패치 구성 요소까지 적어야 합니다. PyPI와 Python 버전은 PEP 440 문법으로, npm과 Node.js 버전은 엄격한 SemVer 문법으로 해석합니다.

PyPI 대상에는 선택 필드 `extras`로 설치할 때 고르는 extra를 적을 수 있습니다. `pip install fastapi[standard]==0.115.6`이라면 `{"namespace": "pypi", "name": "fastapi", "version": "0.115.6", "extras": ["standard"]}`입니다. 이름은 PEP 685 규칙으로 정규화하고 최대 16개까지 받습니다. 그러면 `extra == "…"` 조건이 붙은 요구를 pip와 같은 방식으로 정합니다. 고른 extra의 요구는 적용되고, 나머지는 적용되지 않습니다. 다른 환경 조건이 함께 붙은 요구는 extra 부분만 정하고 나머지 조건은 지금처럼 열어 둡니다. `extras: []`는 extra 없이 설치한다는 뜻이고, 필드를 빼면 지금처럼 extra 조건을 정하지 않은 채 `unknown`으로 둡니다. 예: requests 2.32.3 × pysocks 1.7.1은 `extras`가 없으면 `unknown`, `["socks"]`면 `supported`, `[]`면 `no_declared_relationship`입니다. 마지막 경우에는 `counterpart_extra_not_selected` 알림(`detail`은 그 조건 원문)과 함께 요약에 "requires pysocks only where extra == "socks"; the extras this install selects do not satisfy that, …"를 적습니다. 판정하는 쪽(`pypi` × `pypi`의 첫 번째 대상, `pypi` × `runtime:python`의 PyPI 대상)의 `extras`만 읽고, `get_compatibility_context`도 같은 방식으로 제약의 조건을 정합니다. 응답의 대상에는 정규화한 `extras`를 그대로 돌려줍니다. 레지스트리 문서는 extra와 관계없이 릴리스 단위로 한 번만 조회하고 캐시합니다.

고른 extra 중 그 릴리스가 제공하지 않는 이름이 있으면, pip는 경고만 내고 그 extra 없이 설치합니다. 오타(`fastapi[standrad]`)를 이렇게 놓치기 쉬우므로, 판정하는 쪽은 `subject_extra_not_provided`, `get_compatibility_context`는 `extra_not_provided` 알림(`detail`은 제공되지 않는 extra를 정규화해 쉼표로 이은 것)과 요약 문장 "… provides no extra named 'standrad'; pip warns and installs it without that extra."를 붙입니다. 제공하는 extra는 PyPI JSON의 `provides_extra`(Provides-Extra)와 `requires_dist`의 marker가 이름을 대는 extra를 합쳐서 셉니다. `provides_extra`가 없거나 비어 있으면(오래된 메타데이터, torch처럼 기록하지 않은 릴리스) 제공 목록을 알 수 없으므로 알림을 붙이지 않습니다. 판정은 바꾸지 않습니다.

같은 방식으로 선택 필드 `environment`에 설치 환경의 PEP 508 값을 적을 수 있습니다. 받는 키는 `python_version`, `python_full_version`, `implementation_name`, `implementation_version`, `platform_python_implementation`, `platform_release`, `platform_system`, `platform_version`, `platform_machine`, `os_name`, `sys_platform`입니다. 예: `"environment": {"python_full_version": "3.10.14", "sys_platform": "linux"}`. `python_version`은 `3.12`처럼 major.minor로 적고, `python_full_version`만 적으면 `python_version`을 거기서 채웁니다. 둘이 다른 Python 라인을 가리키면 `environment_inconsistent` 오류입니다. 인터프리터가 항상 함께 돌려주는 값도 채웁니다. `sys_platform`의 `linux`·`darwin`·`win32`와 `platform_system`의 `Linux`·`Darwin`·`Windows`는 서로를 채우고, `os_name`(`posix`·`nt`)도 함께 채웁니다. `implementation_name`의 `cpython`·`pypy`·`graalpy`와 `platform_python_implementation`의 `CPython`·`PyPy`·`GraalVM`도 서로를 채웁니다. 그래서 torch 2.5.1이 triton을 `platform_system == "Linux" and platform_machine == "x86_64" and python_version < "3.13"`에서만 요구할 때, `{"python_version": "3.12", "sys_platform": "linux", "platform_machine": "x86_64"}`만 적어도 그 조건을 판정합니다. Cygwin·MSYS2·FreeBSD·Android·iOS처럼 짝이 하나로 정해지지 않는 값은 채우지 않습니다. 함께 적은 값이 서로 어긋나면(`sys_platform: linux`와 `platform_system: Darwin` 등) `environment_inconsistent` 오류입니다. 응답의 대상에는 채운 값까지 돌려줍니다. 인터프리터가 실제로 돌려주는 값을 그대로 받으므로, 빈 문자열(`platform.machine()`이 모를 때)과 태그 없는 빌드의 `3.14.0+`도 받습니다. 적은 변수가 들어간 비교는 packaging(pip가 쓰는 라이브러리)으로 그대로 평가하고, 적지 않은 변수는 지금처럼 열어 둡니다. 예: `x<2; python_version < "3.11"`은 `{"python_version": "3.10"}`이면 판정하고, `3.12`면 `no_declared_relationship`과 `counterpart_environment_excluded` 알림(`detail`은 그 조건 원문), 요약 문장 "… only where python_version < "3.11"; that does not hold in the stated environment, so pip does not install … for it."을 돌려줍니다. `extras`와 함께 적으면 한 조건을 같이 정합니다. 응답의 대상에는 `environment`를 돌려주고, 레지스트리 문서 조회와 캐시는 `extras`처럼 릴리스 단위입니다. `environment`가 Python을 밝히면 각 PyPI 릴리스의 Requires-Python도 그 Python에 대고 읽습니다. pip는 이 필드를 먼저 확인하므로, 판정과 별개로 판정하는 쪽은 `subject_requires_python_excludes_environment`, 상대는 `counterpart_requires_python_excludes_environment`, `get_compatibility_context`는 `requires_python_excludes_environment` 알림(`detail`은 Requires-Python 원문)과 요약 문장 "… Requires-Python >=3.10 excludes the stated Python 3.9, so pip does not install … in that environment."을 붙입니다. 예: pandas 2.2.3 × numpy 2.2.0을 `{"python_version": "3.9"}`로 물으면 판정은 pandas의 범위만으로 내리고, numpy 2.2.0의 Requires-Python `>=3.10`이 3.9를 배제한다는 알림을 따로 붙입니다. `python_version`만 적었을 때 `>3.12`처럼 그 라인 안에서 패치 버전마다 답이 갈리는 범위는 알림을 붙이지 않습니다. 같은 방식으로 두 릴리스 중 밝힌 CPython 라인용 wheel이 하나도 없는 쪽이 있으면 `subject_`/`counterpart_no_wheel_for_environment`(소스 배포본으로 빌드), 소스 배포본도 없으면 `subject_`/`counterpart_no_distribution_for_environment` 알림과 요약 문장을 붙입니다. 예: pandas 2.2.3 × numpy 1.26.4를 `{"python_version": "3.13"}`로 물으면 "None of pypi:numpy 1.26.4's wheels is built for the stated CPython 3.13, so pip would build it from the source distribution there." `environment`가 운영체제(`sys_platform`의 `linux`·`darwin`·`win32`, 또는 `platform_system`)를 밝히면 그 운영체제용 wheel만, `platform_machine`도 밝히면 그 아키텍처를 설치할 수 있는 wheel만 셉니다. 예: vllm 0.6.3.post1 × torch 2.4.0을 `{"python_version": "3.12", "sys_platform": "darwin", "platform_machine": "arm64"}`로 물으면 vllm은 Linux wheel만 올렸으므로 "… built for the stated CPython 3.12 on macOS arm64, so pip would build it from the source distribution there."를 붙입니다. 플랫폼은 wheel을 빼는 데만 쓰고 추측하지 않습니다. macOS 배포 대상 버전과 Linux의 glibc·musl은 환경 값에 없으므로 어느 쪽이든 맞는다고 보고, 64비트 커널 위의 32비트 인터프리터처럼 `platform_machine`이 인터프리터를 가리키지 않을 수 있는 경우(`x86_64`의 `i686`, Windows `AMD64`·`ARM64`의 `win32` 등)도 맞는다고 봅니다. 읽지 못하는 운영체제(FreeBSD, Emscripten 등)나 서로 어긋나는 `sys_platform`·`platform_system`은 플랫폼 없이 Python 라인만 봅니다. `implementation_name`이 `cpython`이 아니거나 `platform_python_implementation`이 `CPython`이 아니거나, wheel이 하나도 없는 순수 소스 릴리스, Requires-Python이 이미 배제한 릴리스에는 붙이지 않습니다. 판정하는 쪽의 marker나 `extras`가 상대를 설치에서 빼면(`counterpart_environment_excluded`·`counterpart_extra_not_selected`), 상대의 Requires-Python·wheel 알림도 붙이지 않습니다.

판정할 수 있는 관계는 넷입니다. 이 표에 없는 조합은 **외부 조회를 시작하기 전에** 바로 `unknown`으로 끝납니다. 이때 `reason`은 `relation_not_supported`이고, `summary`는 각 인자를 무엇과 비교할 수 있는지 덧붙입니다. 예: npm:react × pypi:django는 "npm:react 19.0.0 can be compared only with another npm release or runtime:node. pypi:django 5.1.4 can be compared only with another PyPI release or runtime:python."

| 비교 대상                 | 서버가 확인하는 선언                                                           | 입력 순서                          |
| ------------------------- | ------------------------------------------------------------------------------ | ---------------------------------- |
| `pypi` × `runtime:python` | PyPI 패키지가 지원하는 Python 범위인 `requires_python`                         | 두 대상을 바꿔 입력해도 같은 질문  |
| `npm` × `runtime:node`    | npm 패키지가 지원한다고 밝힌 Node.js 범위인 `engines.node`                     | 두 대상을 바꿔 입력해도 같은 질문  |
| `pypi` × `pypi`           | 첫 번째 패키지(`subject`)가 요구하는 두 번째 패키지 범위인 `requires_dist`     | **입력 순서에 따라 질문이 달라짐** |
| `npm` × `npm`             | 첫 번째 패키지(`subject`)의 `dependencies`·`optionalDependencies`·`peerDependencies`에 적힌 범위 | **입력 순서에 따라 질문이 달라짐** |

패키지끼리는 `A → B`와 `B → A`가 서로 다른 질문이므로, 서버가 임의로 순서를 바꾸지 않습니다.

**받지 않는 입력** — 모두 도구 오류로 돌려보내며, 알아서 고쳐 주지 않습니다.

- 버전 범위(`>=3.10,<3.14`, `^19`), 접두사 붙은 버전(`v22.17.0`). PyPI 쪽도 npm처럼 범위라고 알려 주고, `==5.1.4`처럼 한 릴리스만 고정한 경우는 `5.1.4`만 넘기라고 안내합니다. npm의 `=19.0.0`은 접두사 오류로 답합니다.
- 이름 자리에 버전이나 조건을 붙인 값(`Django==5.1.4`, `Django[argon2]`, `react@19.0.0`). 오류 메시지가 그 안의 패키지 이름만 `name`에, 정확한 버전은 `version`에, extra는 `extras`에 넘기라고 안내합니다.
- PyPI가 아닌 대상의 `extras`(`extras_not_applicable`), 런타임 대상의 `environment`(`environment_not_applicable`), PEP 508에 없는 `environment` 키(`environment_variable_not_registered`, `extra`는 `extras`로 넘기라고 안내). npm 대상의 `environment`는 `os`·`cpu`·`libc` 외의 키(`environment_variable_not_registered`)와 Node가 보고하지 않는 값(`environment_value_not_registered`, `windows`·`x86_64`처럼 흔한 다른 표기에는 `win32`·`x64` 같은 Node 이름을 안내)을 거부합니다.
- `pypi` × `runtime:python`에서 PyPI 대상의 `environment`가 런타임과 다른 Python(`python_version`·`python_full_version`)이나 CPython이 아닌 구현(`implementation_name`·`platform_python_implementation`)을 적은 경우(`environment_inconsistent`). 런타임이 곧 인터프리터이므로 둘 중 하나를 버리고 답하지 않습니다.
- PyPI 대상의 로컬 버전 레이블(`2.5.1+cu121`, `version_local`). PyPI는 로컬 버전을 받지 않으므로(PEP 440) 그런 빌드는 다른 인덱스에서 온 것입니다. 오류 메시지가 공개 버전(`2.5.1`)을 넘기라고 안내합니다.
- 태그나 릴리스 채널(`latest`, `next`, `lts/iron`). 서버는 태그를 해석하지 않으므로, 오류 메시지가 그 태그가 가리키는 정확한 버전을 넘기라고 안내합니다. npm 와일드카드 `x`는 범위 오류로 답합니다.
- 저장소 경로, 소스 코드, 패키지 설정 파일(manifest), 설치 버전을 고정한 파일(lockfile), 임의 URL
- 지원 대상 종류로 등록되지 않은 `namespace`(`maven`, `runtime:ruby` 등). `runtime:nodejs`, `runtime:Python`, `runtime:cpython`처럼 등록된 런타임을 다르게 적은 이름은 받아 주지 않되, 오류 메시지가 `node`나 `python`을 넘기라고 안내합니다.

---

## 무엇을 돌려주는가

- **`check_compatibility`** — 릴리스 둘을 받아, 한쪽이 선언한 버전 제약을 다른 쪽이 만족하는지 비교합니다. 응답에는 판정, 판정 이유, 근거 URL이 들어 있습니다.
- **`get_compatibility_context`** — 릴리스 하나를 받아, 해당 릴리스가 선언한 버전 제약을 돌려줍니다. 런타임 릴리스는 선언하는 제약이 없으므로, 대신 공식 출처가 밝힌 공개일과 해당 릴리스 라인의 지원 종료 상태를 `lifecycle`로 돌려줍니다. 지원 종료일을 아직 발표하지 않은 경우와 공식 지원 일정 자료를 읽지 못한 경우는 여기서도 서로 다르게 표시합니다. `summary`는 지원 일정 자료를 읽은 시점을 기준으로, 이미 지난 지원 종료일은 과거형("its release line reached end of life on 2025-04-30."), 아직 오지 않은 날은 "reaches end of life on …"으로 적습니다. 이 도구는 다른 릴리스와 비교하거나 호환 여부를 판정하지 않습니다. 제약을 돌려줄 때 `summary`에는 제약 개수와 함께, 조건 없이 선언된 런타임 범위를 원문 그대로 적습니다. 예: "pypi:django 5.2: 6 declared constraint(s) from registry metadata. It requires runtime:python >=3.10." 제약 중 extra나 환경 조건(marker)이 있어야 적용되는 것, npm이 설치하지 않을 수도 있는 optional 피어·`optionalDependencies`가 있으면 그 개수도 적습니다. 예: httpx 0.27.0은 "Conditional on an extra or environment marker: 7 of them.", vite 6.0.0은 "Optional, so npm can leave them uninstalled: 12 of them." PyPI 대상에 `extras`나 `environment`를 적으면 그 값으로 정해진 조건은 더 이상 조건부로 세지 않습니다. 조건이 성립하지 않아 pip가 건너뛰는 제약 수는 "Skipped by pip in the stated install, because their marker does not hold there: N of them."으로 따로 적습니다(예: torch 2.5.1을 `{"python_version": "3.12", "sys_platform": "darwin", "platform_machine": "arm64"}`로 물으면 24개 중 14개). 각 제약의 `explanation` 끝에도 "It does not hold for this install, so pip skips this requirement." 또는 "It holds for this install, so pip applies this requirement."를 붙입니다.

다음 JSON은 `check_compatibility`에 Django 5.2와 asgiref 3.8.1을 비교하도록 요청하는 예입니다.

```json
{
  "subject": { "namespace": "pypi", "name": "django", "version": "5.2" },
  "counterpart": { "namespace": "pypi", "name": "asgiref", "version": "3.8.1" }
}
```

다음 JSON은 설명에 필요한 필드만 남긴 응답 예입니다.

```json
{
  "verdict": "supported",
  "summary": "pypi:asgiref 3.8.1 satisfies pypi:django 5.2's Requires-Dist, backed by 1 source(s). Declared range: >=3.8.1.",
  "evidence": [
    {
      "id": "evidence-1",
      "url": "https://pypi.org/project/django/5.2/",
      "substantiates": "django 5.2 declares Requires-Dist: asgiref>=3.8.1.",
      "expression": ">=3.8.1"
    }
  ],
  "verdict_evidence_ids": ["evidence-1"]
}
```

| 결과          | 의미                                           |
| ------------- | ---------------------------------------------- |
| `supported`   | 정확한 버전 조합을 지지하는 명시적 근거가 있음 |
| `unsupported` | 정확한 버전 조합을 배제하는 명시적 근거가 있음 |
| `unknown`     | 현재 근거로 어느 쪽도 증명할 수 없음           |

`summary`는 규칙 이름 대신 게시자가 범위를 적은 메타데이터 필드 이름(`Requires-Python`, `Requires-Dist`, `engines.node`, `dependencies`, `peerDependencies`, `optionalDependencies`)으로 근거를 가리킵니다. 예를 들어 styled-components 6.1.13 × react 19.0.0은 "npm:styled-components 6.1.13's peerDependencies has no upper bound …"로, chokidar 3.6.0 × fsevents 2.3.3은 "satisfies npm:chokidar 3.6.0's optionalDependencies"로 적어 어느 선언을 근거로 했는지 바로 보입니다. 근거가 여러 필드에 걸쳐 있으면 규칙의 기본 필드 이름(npm 의존성은 "dependency declarations")을 씁니다.

`supported`나 `unsupported`일 때 `summary` 끝에는 판정 근거가 된 선언 범위를 `Declared range: …` 문장으로 그대로 옮겨 적습니다. 근거 목록을 열지 않아도 어떤 범위 때문에 그런 판정이 나왔는지 알 수 있고, 같은 범위는 한 번만 적습니다. 서로 다른 범위가 여럿이면 한 문장에 모으고, 환경 조건(marker) 하나가 붙은 범위에는 그 조건을 `where`로 덧붙입니다. 예를 들어 pandas 2.2.3이 `python_version`별로 나눠 적은 numpy 요구는 `Declared ranges: >=1.22.4 where python_version < "3.11"; >=1.23.2 where python_version == "3.11"; >=1.26.0 where python_version >= "3.12".`로 적어 어떤 Python에 어느 범위가 적용되는지 보여 줍니다. 조건이 없거나 같은 범위가 여러 조건으로 나뉘어 있으면 범위만 적습니다. `unsupported`인데 인용한 PyPI 범위가 하나이고 조항(clause)이 세 개 이상이면, 그중 상대 버전이 어긴 조항만 따로 적습니다. 예를 들어 fastapi 0.115.0 × pydantic 2.1.0은 `Declared range: !=1.8,!=1.8.1,!=2.0.0,!=2.0.1,!=2.1.0,<3.0.0,>=1.7.4.` 뒤에 `Within that range, pypi:pydantic 2.1.0 fails !=2.1.0.`을 붙입니다. `<2.3,>=1.23.5`처럼 조항이 두 개 이하인 범위, 모든 조항을 어긴 경우, `||`로 묶인 npm 범위에는 붙이지 않습니다. 버전 지정 없이 이름만 적힌 요구(`Requires-Dist: setuptools`)는 "Declared range: none; the requirement names no version specifier."으로 적습니다. `unknown`일 때는 판정 이유를 설명하는 첫 원인이 범위 자체에 관한 것(`open_upper_bound`, `release_order_unavailable`, `stale_lower_bound`, `lifecycle_unavailable`, `claim_outside_range`)일 때만 그 범위를 같은 방식으로 적습니다. 예를 들어 eslint 9.15.0 × Node.js 21.0.0은 `Declared range: ^18.18.0 || ^20.9.0 || >=21.1.0.`으로 21.0.0이 빠진 범위를 보여 줍니다. URL·태그로 선언된 경우(`declared_without_range`)와 읽을 수 없는 범위(`uncomparable_claim`)는 적지 않습니다.

서버의 응답 자료형은 `supported`와 `unsupported` 판정에 직접 근거가 **적어도 하나** 포함되도록 강제합니다. `verdict_evidence_ids`에는 `evidence` 목록 중 판정을 직접 뒷받침하는 항목의 `id`가 들어갑니다. `unknown`은 도구 실행 실패가 아니라 현재 근거만으로 결론을 낼 수 없다는 정상적인 판정입니다. `unknown` 응답에는 결론을 막은 원인과 추가로 확인할 자료가 정해진 코드 값으로 들어갑니다.

상한 없는 제약이 선언된 뒤 상대 릴리스가 출시된 경우에는 `decision_causes`에 `open_upper_bound`가 들어가며, 이 원인에는 더 최신인 선언 주체 릴리스를 확인하라는 `next_actions: ["check_newer_declaring_release"]`가 포함됩니다. 이때 서버는 선언 주체 패키지의 최신 릴리스(npm은 packument의 `dist-tags.latest`, PyPI는 프로젝트 문서의 `info.version`)를 보조 조회로 읽어 `latest_declaring_version`에 담으므로, 다음에 어떤 버전으로 다시 물어야 하는지 바로 알 수 있습니다. npm에서 packument의 `time` 항목에 선언 주체 릴리스보다 새로운 버전이 하나도 없으면(다른 dist-tag의 프리릴리스 포함) 더 확인할 릴리스가 없으므로 `next_actions`는 빈 목록이 되고, `summary`에도 그 사실을 적습니다. 예를 들어 ts-node 10.9.2는 `latest` 태그가 가리키는 릴리스지만 `beta` 태그에 11.0.0-beta.1이 있어서, ts-node 10.9.2 × typescript 5.6.3에서는 `next_actions`가 남습니다. PyPI의 `info.version`은 프리릴리스를 건너뛰므로 더 새 릴리스가 없다는 근거가 되지 못해, PyPI에서는 `next_actions`를 그대로 둡니다. 최신 릴리스를 읽지 못하면 `latest_declaring_version`은 비어 있고 `next_actions`는 그대로 남습니다. 출시일 자료가 없어 두 릴리스의 순서를 정할 수 없는 경우에는 서로 다른 원인인 `release_order_unavailable`이 들어가며, 같은 질문을 반복하게 만드는 `next_actions`는 제공하지 않습니다.

의존성을 버전 범위가 아니라 git 저장소·URL·경로·GitHub 축약(`user/repo`)·dist-tag(`latest`)로 선언했거나 PyPI 직접 참조(`pkg @ https://…`)로 선언했으면, 그 선언을 근거로 남기고 `decision_causes`에 `declared_without_range`를 넣어 `unknown`으로 답합니다. 선언은 있지만 어느 레지스트리 릴리스도 허용하거나 배제하지 않으므로, "관계를 선언하지 않았다"(`no_declared_relationship`)고 답하지 않습니다. 다른 패키지를 가리키는 npm 별칭(`npm:other@^1`)은 그 이름에 대한 선언이 아니므로 여기에 해당하지 않습니다.

게시자가 밝힌 지원 범위(npm `engines.node`)가 해당 버전을 포함하지 않으면, 그 범위는 해당 버전을 지원하지도 배제하지도 않는 것으로 보고 `decision_causes`에 `claim_outside_range`를 넣어 `unknown`으로 답합니다. 이때 `position`에 버전이 범위의 어느 쪽에 있는지 적습니다. `below`는 `||`로 묶인 모든 범위보다 오래된 버전, `above`는 모든 범위보다 새로운 버전, `between`은 그 사이(예: `^18.18.0 || ^20.9.0`의 19.x)입니다. 요약에도 같은 내용을 적어서, eslint 9.15.0 × Node.js 18.17.0은 "Node.js 18.17.0은 eslint 9.15.0이 밝힌 범위의 어떤 버전보다도 오래되었다"고 알려줍니다. 판정은 여전히 `unknown`입니다. 다만 npm은 이 범위를 설치 때 실제로 확인해서, 범위 밖 Node.js에서는 EBADENGINE 경고를 내고 `engine-strict`가 켜져 있으면 설치를 거부합니다. 그래서 npm의 `satisfies`로 확인했을 때 범위 밖이면 판정과 별개로 `notices`에 `engines_node_mismatch`와 그 `engines.node` 근거를 붙이고, 요약 끝에 "npm warns (EBADENGINE) when installing npm:eslint 9.15.0 on runtime:node 18.17.0, which its engines.node range leaves out, and refuses when engine-strict is set."처럼 적습니다. 상한이 없어 `open_upper_bound`가 된 경우처럼 범위 안에 있으면 붙이지 않습니다. npm의 엔진 검사는 의존성 범위와 달리 프리릴리스도 범위에 맞추므로(`>=18`이 `22.0.0-rc.1`을 받아들임), 프리릴리스 Node.js에는 이 알림을 붙이지 않습니다. npm 릴리스가 `engines.node`를 아예 적지 않았으면(예: vue 3.5.13) 판정은 `evidence_not_found`이지만, 매니페스트를 읽지 못한 것이 아니라 범위가 없는 것이므로 `notices`에 `engines_node_undeclared`를 붙이고 "npm checks no Node.js version when installing it; its publisher states nothing about which versions it runs on."을 요약 끝에 적습니다.

`notices`는 판정을 바꾸지 않는 참고 사항입니다. 비교한 릴리스가 레지스트리에서 철회(yank)됐으면 `subject_yanked` 또는 `counterpart_yanked`가, npm 게시자가 해당 버전을 사용 중단(deprecated)으로 표시했으면 `subject_deprecated` 또는 `counterpart_deprecated`가 들어갑니다. 게시자가 사유나 안내 문구를 남긴 경우 그 문구가 `detail` 필드에 그대로 들어갑니다. `detail`은 게시자가 쓴 글이므로 사실 확인된 내용이 아니라 게시자의 주장으로 다뤄야 합니다. `get_compatibility_context`도 조회한 릴리스 자체가 철회되거나 사용 중단된 경우 같은 `notices`를 돌려줍니다. 두 도구 모두 이 경우 `summary` 끝에 "… has been yanked from PyPI; pip installs it only when that exact version is pinned." 또는 "… is marked deprecated by its publisher, and npm warns when installing it."을 덧붙입니다. 게시자 문구는 요약에 옮기지 않고 `detail`에만 둡니다. PyPI 릴리스는 프로젝트 전체의 PEP 792 상태도 PyPI JSON simple index(`/simple/<name>/`)에서 함께 읽습니다(`pypi_project_status`, 보조 조회). 프로젝트가 `archived`(더 이상 릴리스를 낼 계획 없음), `deprecated`(유지관리자가 쓸모없어졌다고 표시), `quarantined`(PyPI가 안전하지 않다고 보고 파일을 내주지 않아 pip로 설치할 수 없음)이면 `subject_project_status` 또는 `counterpart_project_status`(`detail`은 상태와, 있으면 유지관리자의 사유 원문)와 요약 문장을 붙입니다. 예: aioredis와 typed-ast는 `archived`이며 "PyPI marks the aioredis project as archived: its maintainers expect no further releases."가 붙습니다. `active`이거나 상태를 적지 않은 프로젝트에는 붙이지 않습니다. `detail`은 이 밖에도 몇몇 코드에만 채워지며, 코드별로 무엇이 들어가는지는 두 도구의 출력 스키마(`NoticeOut.detail`의 description)에 적혀 있습니다. 나머지 코드에서는 항상 `null`입니다.

MCP 클라이언트는 `tools/list` 응답에 포함된 JSON 스키마에서 전체 응답 필드와 허용 값을 확인할 수 있습니다. 두 도구 모두 공식 출처를 읽기만 하고 아무것도 바꾸지 않으므로, `tools/list`에 `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, 외부 출처를 조회한다는 뜻의 `openWorldHint: true`를 함께 표시합니다.

---

## 판정 규칙

서버는 근거가 판정에 미치는 영향에 따라 근거를 A, B, C 세 등급으로 나눕니다.

| 등급  | 포함되는 근거                                                                                       | 판정에서 하는 역할                                       |
| ----- | --------------------------------------------------------------------------------------------------- | -------------------------------------------------------- |
| **A** | 설치에 필요한 버전 조건인 `requires_python`, `requires_dist`, npm `dependencies`·`optionalDependencies`·`peerDependencies` | 조건을 만족하면 지원, 위반하면 비지원으로 판정할 수 있음 |
| **B** | npm 게시자가 적은 `engines.node`                                                                    | 게시자가 밝힌 지원 또는 비지원 범위로 사용               |
| **C** | PyPI 페이지에서 지원 Python 버전을 표시하는 `Programming Language :: Python` 분류 항목(classifier)  | 다른 근거를 보강할 수 있지만 단독 판정에는 사용하지 않음 |

- **A 등급의 필수 설치 조건을 위반하면 항상 `unsupported`입니다.** 게시자가 밝힌 지원 범위에 반대 내용이 있어도 필수 설치 조건을 우선하며, 서로 다른 내용이 발견됐다는 사실은 응답의 `notices` 필드에 남깁니다.
- `peerDependenciesMeta`에서 `optional: true`로 표시한 npm 피어 의존성도 A 등급 설치 조건으로 판정합니다. npm은 이 피어를 함께 설치하지 않지만, 이미 설치된 복사본이 범위를 벗어나면 충돌로 보고하기 때문입니다. `get_compatibility_context`의 `explanation`과 근거 설명에는 선택적 피어라는 사실을 따로 적습니다.
- npm `optionalDependencies`도 A 등급 설치 조건으로 판정합니다. npm은 설치할 수 없는 환경(예: macOS가 아닌 곳의 `fsevents`)에서는 건너뛰지만, 설치할 때는 범위를 벗어난 버전을 설치하지 않기 때문입니다. 같은 이름이 `dependencies`에도 있으면 npm처럼 `optionalDependencies` 쪽을 읽습니다. `get_compatibility_context`의 `explanation`에는 선택적 의존성이라는 사실을 따로 적습니다.
- npm의 `engines.node` 불일치는 npm 설정 `engine-strict`를 켠 경우에만 설치를 막습니다. 서버는 `engines.node`를 필수 설치 조건이 아니라 게시자가 밝힌 지원 범위로 취급합니다.
- **최대 버전을 적지 않은 제약을 "앞으로 나올 모든 릴리스를 지원한다"로 넓혀 읽지 않습니다.** 패키지가 배포될 때 이미 지원이 끝난 런타임도 설치 조건만으로 공식 지원한다고 판단하지 않고 추가 근거를 요구합니다. npm의 정확 버전 고정(예: `2.1.0` 또는 `=2.1.0`)은 허용 범위의 하한과 상한이 모두 정해진 조건이므로 상한 없는 제약으로 취급하지 않습니다. 이 규칙은 설치 조건(A 등급)뿐 아니라 게시자가 밝힌 지원 범위(B 등급, npm `engines.node`)에도 똑같이 적용됩니다. 예를 들어 `engines.node: ">=0.10.0"`은 그 뒤에 나온 Node.js 22를 지원한다는 진술로 읽지 않습니다. npm의 `||`로 묶인 범위는 묶인 범위별로 판단하므로, `^18.0.0 || >=20.0.0`에서 18.x는 상한이 정해진 `^18.0.0`이 허용하는 버전으로 보고, 22.x는 상한 없는 `>=20.0.0`만 허용하는 버전으로 봅니다.
- **지원 종료일을 확인하지 못한 채로 지원한다고 판단하지 않습니다.** 최대 버전이 없는 제약을 판정할 때는 상대 런타임이 이미 지원 종료됐는지 확인해야 합니다. 공식 지원 일정 자료를 읽지 못했다면 그 사실을 `decision_causes`의 `lifecycle_unavailable`로 알리고 `unknown`을 반환합니다. **공식 출처가 지원 종료일을 아직 발표하지 않은 경우와 조회에 실패한 경우는 서로 다르게 처리합니다.**
- **릴리스가 없다는 판정과 조회하지 못했다는 판정을 구분합니다.** 공식 릴리스 목록을 읽은 결과 해당 버전이 없으면 `release_not_found`이고, 목록 자체를 읽지 못하면 `lookup_failed`입니다. 조회 실패를 "그런 버전은 없다"로 바꾸어 답하지 않습니다. `check_compatibility`와 `get_compatibility_context` 모두 `release_not_found`이면 찾지 못한 PyPI·npm 패키지의 latest 릴리스를 한 번 더 조회해, 패키지는 있고 버전만 없으면 `notices`에 `subject_version_not_found`(또는 `counterpart_version_not_found`)와 latest 버전을 `detail`로, 패키지 자체가 없으면 `subject_package_not_found`(또는 `counterpart_package_not_found`)를 붙이고 요약 끝에 같은 내용을 적습니다. npm 이름은 대소문자를 구분하므로, 대문자가 든 npm 이름(예: `React`)이 없으면 소문자 이름도 조회해 있으면 그 이름(`react`)을 `detail`에 담고 요약에도 적습니다. 패키지는 있는데 버전만 없을 때 요청한 버전과 같은 릴리스 라인(major.minor, 없으면 major)에 정식 릴리스가 있고 그것이 latest와 다르면 `subject_newest_in_line`(또는 `counterpart_newest_in_line`)에 그 버전을 담고 요약에 "Its newest release in the 5.1.x line is 5.1.15."처럼 적습니다. django 5.1.99처럼 patch 번호를 잘못 적었을 때 다음 major가 아니라 바로 옆 릴리스를 알려 주려는 것입니다. 버전 목록은 이미 읽는 문서에서 가져옵니다. npm은 packument의 `time` 맵, PyPI는 프로젝트 상태를 읽는 simple index 페이지의 PEP 700 `versions` 목록이며, 그 목록을 읽지 못하면 이 안내만 빠집니다. 프리릴리스와 dev 릴리스는 고르지 않습니다. 런타임(`runtime:python`, `runtime:node`)도 같은 방식으로 안내합니다. 공식 릴리스 인덱스에는 latest 표시가 없으므로, 방금 읽은 python.org·nodejs.org 인덱스의 최신 정식 릴리스를 `version_not_found`의 `detail`에 담아 "nodejs.org lists 22.17.0 as the newest Node.js release."처럼 적고, 같은 라인의 최신 릴리스를 덧붙입니다(Node.js 20.99.0이면 20.x 라인). 인덱스를 다시 요청하지는 않습니다. 이 조회는 선택 조회라 실패해도 판정은 그대로이며 안내만 빠집니다. 반대로 `lookup_failed`이면 두 도구 모두 요약 끝에 실패한 필수 조회마다 출처 id(`sources_checked`의 `source`), 대상 릴리스, 실패 이유(시간 초과, 요청 제한, 예상 밖 HTTP 상태, 문서 형식 오류 등)를 한 문장씩 적습니다.
- **환경 조건(marker)이나 extra가 붙은 설치 조건이 해당 버전을 배제하면 `supported`를 내지 않습니다.** 조건 없는 설치 조건을 만족하더라도, 특정 환경에서만 적용되는 조건이 그 버전을 막는다면 모든 환경에서 지원한다고 말할 수 없으므로 `unknown`을 반환합니다. 조건 없는 설치 조건을 위반하면 여전히 `unsupported`입니다.
- **환경 조건이나 extra가 붙은 설치 조건이 해당 버전을 상한 없는 범위로 허용하고, 같은 의존성에 조건 없는 설치 조건이 함께 판정됐다면 그 조건부 조건은 판정 이유로 보고하지 않습니다.** 예를 들어 matplotlib 3.9.2는 `numpy>=1.23`과 `numpy>=1.25; extra == "dev"`를 함께 적습니다. numpy 2.1.0에 대한 판정 이유는 조건 없는 `numpy>=1.23`에 상한이 없다는 점이고, extra 조건은 결론을 바꾸지 못하므로 `limitations`에만 남깁니다. 상한이 있는 조건부 조건은 지금처럼 판정 이유로 보고합니다.
- **Python 버전별로 나눠 적은 설치 조건은, 나눈 조건이 모든 Python 버전을 빠짐없이 덮을 때만 하나의 조건으로 읽습니다.** 예를 들어 pandas 2.2.3은 numpy 요구를 `python_version < "3.11"`, `== "3.11"`, `>= "3.12"` 세 줄로 나눠 적습니다. 어느 Python 버전에서든 이 가운데 한 줄이 적용되므로, 세 줄이 모두 numpy 2.1.0을 허용하면 `supported`, 모두 numpy 1.21.0을 배제하면 `unsupported`입니다. 줄마다 결론이 다르거나(numpy 1.24.0은 3.12 이상에서만 배제), 덮지 못하는 Python 버전이 있거나, 환경 조건이 붙은 줄 가운데 하나라도 `python_version`을 `"X.Y"` 형식 값과 `<`, `<=`, `>`, `>=`, `==`, `!=`로 비교하는 것 말고 다른 조건을 쓰면 지금처럼 `unknown`입니다. extra가 붙은 줄은 기본 설치에 포함되지 않으므로 이 판단에 들어가지 않습니다. 덮는지 여부는 몇몇 버전을 골라 시험하는 방식이 아니라, 조건에 적힌 값들이 나누는 모든 구간을 하나씩 확인해서 판단합니다.
- **같은 의존성에 환경 조건과 extra 조건이 함께 걸려 있으면 `decision_causes`에서 환경 조건을 먼저 보고합니다.** 환경 조건은 기본 설치에도 적용될 수 있지만 extra는 설치하는 쪽이 고를 때만 적용되기 때문입니다. 예를 들어 sqlalchemy 2.0.36은 greenlet을 `python_version < "3.13" and (platform_machine == …)` 조건과 extra 여섯 개(`asyncio`, `aiomysql` 등)로 요구하는데, 요약은 extra가 아니라 플랫폼 조건을 먼저 적습니다.
- **조건부 판정 이유(`conditional_claim`)에는 조건이 맞는 환경에서 그 선언의 범위가 상대 릴리스를 어떻게 읽는지를 `range_reading`으로 함께 적습니다.** 값은 `admits`(범위가 허용하고 상한이 있음), `admits_without_upper_bound`(허용하지만 상한이 없음), `excludes`(배제)이고, 범위를 비교할 수 없거나 같은 조건에 범위가 여럿이면 `null`입니다. 이것은 그 환경에서의 판정이 아니라 범위를 읽은 결과입니다. 상한 없는 범위는 조건 없는 선언과 마찬가지로 출시 순서를 따져야 지원 여부를 말할 수 있습니다. 요약에도 범위를 원문 그대로 인용해 적습니다. 예를 들어 httpx 0.28.1 × h2 4.1.0은 "Where it applies, its declared range <5,>=3 admits pypi:h2 4.1.0."으로 끝납니다.
- 공식 지원 범위를 설명하는 명시적 진술끼리 충돌하면 한쪽을 고르지 않고 `unknown`을 반환합니다.
- 서로 다른 패키지 생태계의 버전 문법을 **서로 바꾸어 해석하지 않습니다.** 두 값의 버전 체계가 다르면 비교하지 않습니다.

입력이 정해진 형식을 어긴 경우(필수 필드 누락, 정의되지 않은 필드, 등록되지 않은 `namespace`, 범위 버전)는 도구 오류를 반환합니다. 입력은 올바르지만 근거가 부족하거나 충돌하거나 외부 자료 조회가 실패한 경우에는 `unknown`을 반환합니다.

---

## 제한사항

**1. 판정 근거는 기계가 읽을 수 있는 공식 자료로 한정됩니다.** 서버는 패키지 레지스트리가 게시한 메타데이터와 Python·Node.js가 게시한 릴리스 목록 및 지원 일정만 사용합니다. 사람이 공식 문서를 읽고 정리해야만 알 수 있는 내용, 예를 들어 문서로만 밝힌 지원 정책, 호환성을 깨뜨리는 변경(`breaking_change`), 지원 중단 예고(`deprecation`)는 판정에 사용하지 않습니다. **요청 처리 과정에서 언어 모델을 사용하지 않기 때문에 답변 범위는 좁지만, 사용자는 모든 판단 근거를 직접 검증할 수 있습니다.**

**2. 외부 출처를 조회하지 못하면 판정하지 않습니다.** 서버는 저장소에 사본을 두지 않으므로, 공식 출처를 읽지 못하면 답을 만들어 내지 않고 `unknown`을 반환합니다. 연결 끊김, 응답 시간 초과, 500·502·503·504 같은 일시적인 실패는 한 번 다시 시도하고, 그래도 실패하면 `unknown`입니다. 404, 429(요청 한도 초과), 그 밖의 상태 코드나 잘못된 응답은 다시 시도하지 않습니다. 응답의 `sources_checked` 항목은 어떤 출처를 어떤 대상으로 조회했고 결과가 무엇이었는지 한 줄씩 기록하며, 필수 조회와 보조 조회를 `required` 값으로 구분합니다. 릴리스 목록 조회는 필수이고, 지원 종료일 조회, npm 게시 시점 조회, PyPI wheel 메타데이터 조회(`pypi_core_metadata`), 최신 릴리스 조회(`npm_latest`, `pypi_latest`), PyPI 프로젝트 상태 조회(`pypi_project_status`), PyPI 파일 목록 조회(`pypi_index_files`)는 보조입니다. 보조 조회가 실패해도 요청 전체가 실패하지는 않지만, 그 사실은 `source_unavailable` 제한 사항으로 남고 그 조회에 의존하는 판정은 내리지 않습니다.

PyPI가 해당 릴리스의 의존성 목록을 기록하지 않은 경우(`requires_dist`가 `null`)도 있습니다. PyPI JSON은 처음 올라간 파일의 메타데이터에서 이 값을 채우므로, 실제 의존성이 있어도 이렇게 나오는 릴리스가 많습니다(예: botocore가 필요한 boto3 1.9.0, numpy가 필요한 matplotlib 3.3.4·pandas 0.20.0). 이때 서버는 그 릴리스 wheel의 메타데이터 파일(`METADATA`)을 읽어 의존성 목록을 채웁니다. 메타데이터는 wheel마다 다를 수 있으므로, wheel이 덮는 운영체제(Linux·macOS·Windows·플랫폼 무관)와 Python 주 버전 조합마다 wheel 하나씩, 최대 6개를 읽습니다. 모든 파일이 같게 적은 패키지 요구만 릴리스의 요구로 쓰고, 파일마다 다르게 적은 패키지(예: pandas 0.20.0의 Python 2용 wheel은 `python-dateutil`, Python 3용은 `python-dateutil (>=2)`)는 빼며, 그때는 목록이 여전히 기록되지 않은 것으로 보아 `dependency_metadata_unrecorded`를 유지하고 `pypi_core_metadata` 행의 `detail`을 `wheels_disagree`로 둡니다. 메타데이터를 읽을 수 없는 조합이 있거나 조합이 6개를 넘으면 읽지 않습니다. PyPI는 이 파일을 wheel 옆에 따로 제공하고(PEP 658) JSON에 그 SHA-256 해시를 적어 두므로, 서버는 받은 파일의 해시가 PyPI가 적은 값과 같을 때만 씁니다. 이 파일의 `Requires-Dist`는 JSON의 `requires_dist`와 같은 A 등급 근거가 되고, 근거의 `url`은 그 메타데이터 파일을 가리킵니다. 그래서 boto3 1.9.0 × botocore 1.12.5는 `supported`, botocore 1.13.0은 `unsupported`이고, 파일에 `Requires-Dist`가 하나도 없는 numpy 2.2.0 × six 1.16.0은 `no_declared_relationship`입니다. 이 조회는 보조 조회이며 `sources_checked`에 `pypi_core_metadata`로 표시됩니다. `check_compatibility`에서는 상대가 PyPI 패키지일 때만 읽고, 상대 쪽 파일은 판정 대상이 상대를 선언하지 않았을 때 상대의 역방향 선언을 찾기 위해서만 읽습니다.

메타데이터 파일을 제공하는 wheel이 없거나(sdist만 있는 릴리스 등) 파일을 읽지 못했거나 해시가 다르면, 서버는 이를 "의존성이 없다"로 읽지 않습니다. 이때는 `no_declared_relationship` 대신 `evidence_not_found`를 반환하고, `limitations`에 `dependency_metadata_unrecorded`를 남깁니다. `get_compatibility_context`도 같은 제한 사항을 표시합니다. 두 도구 모두 `summary` 끝에도 PyPI 메타데이터에 의존성 목록이 기록되지 않았다는 문장을 붙여, "근거를 찾지 못했다"를 "의존성이 없다"로 읽지 않게 합니다.

규칙은 방향이 있어서 `react` × `react-dom`은 react가 react-dom에 대해 선언한 것만 봅니다. react는 아무것도 선언하지 않으므로 판정은 `unknown`(`no_declared_relationship`)으로 남습니다. 하지만 반대쪽 react-dom이 react를 피어로 요구한다면, 서버는 이미 읽은 그 선언을 `notices`의 `counterpart_declares_subject`와 해당 근거로 함께 돌려주고, 요약 끝에 두 인자를 바꿔서 다시 확인하라고 덧붙입니다. 이 선언으로 판정을 바꾸지는 않습니다. 상대의 선언이 환경 조건(marker)에서만 적용되면 `detail`에 그 marker를 적고, 요약도 "… does declare a requirement on pypi:pip 24.3.1, but only where extra == \"test\" holds; swap the two arguments and state the extras or environment it reads …"처럼 바꿉니다(예: pip 24.3.1 × setuptools 75.6.0). 상대 대상에 적은 `extras`·`environment`가 그 조건을 배제하면 알림을 붙이지 않습니다. 의존성 목록이 기록되지 않아 `evidence_not_found`가 나올 때(numpy 2.1.0 × pandas 2.2.3)도 같습니다.

`npm:node`나 `pypi:python`처럼 런타임 이름을 패키지로 넘긴 경우도 있습니다. npm의 `node`는 Node.js 바이너리를 배포하는 별도 패키지이고 PyPI에는 `python` 프로젝트가 없어서, engines.node나 requires_python은 평가되지 않습니다. 판정이 `unknown`이면 `notices`에 `runtime_named_as_package`를 붙이고 요약 끝에 `runtime` 네임스페이스를 쓰라고 안내합니다. 실제로 `npm:node` 패키지를 의존성으로 선언한 경우처럼 판정이 나오면 붙이지 않습니다.

`requests 2.32.3` × `requests 2.31.0`처럼 두 인자가 같은 패키지의 다른 릴리스라면, 릴리스는 자기 패키지의 다른 릴리스에 대해 아무것도 선언하지 않으므로 답은 `unknown`입니다. 이런 질문은 대개 "업그레이드해도 되는가"를 묻는 것인데, 호환성을 깨뜨리는 변경은 이 서버가 읽는 선언에 없습니다. 그래서 판정이 `unknown`이면 `notices`에 `same_package`를 붙이고, 요약 끝에 이 검사로는 두 릴리스 사이를 옮겨도 되는지 답할 수 없다고 적습니다. 이름은 정규화한 뒤 비교하므로 `Requests`도 같은 패키지로 봅니다. 두 릴리스가 밝힌 런타임 범위(PyPI `Requires-Python`, npm `engines.node`)가 다르면 `same_package_runtime_requirement_changed` 알림에 오래된 릴리스부터 각 범위를 그대로 적고(`Requires-Python >=3.7 in 2.31.0, >=3.8 in 2.32.3`, 범위가 없으면 `none`), 요약 끝에 "The two releases state different Python requirements: …"를 붙입니다. 두 릴리스 사이를 옮길 때 바로 영향을 주는, 이미 읽은 사실이기 때문입니다. marker 조건이 붙은 범위는 어떤 환경에 적용될지 알 수 없어 넣지 않고, 두 범위가 같으면 붙이지 않습니다. 기본 설치가 항상 적용하는 의존성 목록이 다르면 `same_package_dependencies_changed` 알림에 패키지마다 한 항목씩 `; `로 이어 적습니다(`added pydantic-core ==2.27.2; dropped six; changed typing-extensions >=4.2.0 to >=4.12.2`). PEP 440 범위 안에 쉼표가 있어 항목 구분에는 `; `를 씁니다. marker·extra가 붙은 의존성과 npm 선택적 peer·optionalDependencies는 설치 환경에 따라 달라 비교하지 않고(호출자가 밝힌 extras·environment와 상관없이 게시된 marker 기준), npm 별칭 의존성은 `string-width-cjs npm:string-width@^4.2.0`처럼 설치 이름과 실제 패키지를 함께 적어 비교하며, PyPI가 `Requires-Dist`를 기록하지 않은 릴리스는 의존성이 없다고 읽지 않으므로 이 알림을 붙이지 않습니다. 목록이 200자 이하이면 요약에 "Their default dependencies differ, older to newer: …"로 그대로 적고, 더 길면 알림을 보라는 문장만 붙입니다.

PyPI 패키지 × Python 런타임에서는 `requires_python`이 그 버전을 받아들여도, 릴리스가 올린 wheel 중 그 CPython 버전에 맞는 것이 없을 수 있습니다. 예를 들어 numpy 1.26.4는 `>=3.9`를 선언하지만 CPython 3.13용 wheel이 없습니다. 이때는 판정을 바꾸지 않고 `notices`에 `no_wheel_for_runtime`(소스 배포판으로 빌드해야 함) 또는 `no_distribution_for_runtime`(소스 배포판도 없어 설치할 파일이 없음)을 붙이고, 요약 끝에 그 사실을 적습니다. wheel의 인터프리터·ABI 태그를 보고, PyPI 대상의 `environment`가 운영체제나 아키텍처를 밝히면 PyPI 쌍과 같은 규칙으로 그 플랫폼용 wheel만 셉니다. 요약에도 "… built for runtime:python 3.12.0 on macOS arm64 …"처럼 플랫폼을 적습니다. 밝히지 않으면 플랫폼 태그는 보지 않습니다. 디버그(`cp313d`)·free-threaded(`cp313t`) ABI는 기본 빌드에 맞지 않는 것으로 봅니다. yank된 파일은 pip처럼, 그 버전에 맞는 파일이 모두 yank됐을 때만 정확한 버전 지정 설치에 쓰인다고 봅니다. wheel 없이 소스 배포판만 올리는 패키지는 모든 버전에서 똑같이 빌드하므로 알리지 않습니다. 반대로 `requires_python`이 그 버전을 배제해 `unsupported`이면, pip는 파일을 보기 전에 그 릴리스를 건너뜁니다. 그래서 `notices`에 `pip_skips_release`를 붙이고 요약 끝에 "버전을 고정한 설치는 맞는 배포판을 찾지 못하고, 고정하지 않은 설치는 `Requires-Python`이 그 Python을 받아들이고 그 환경에 설치할 수 있는 파일이 있는 가장 새 릴리스를 고른다"는 문장을 적습니다(예: numpy 1.26.4 × Python 3.13.0). 그 릴리스가 무엇인지는 지금 PyPI simple index의 파일 목록(`files`)으로 정합니다. yank되지 않은 파일 중 `requires-python`이 그 Python을 받아들이고, 소스 배포판이거나 그 CPython(밝힌 플랫폼이 있으면 그 플랫폼)에 맞는 wheel인 파일이 있는 가장 새 정식 릴리스를 `pip_picks_release` 알림(`detail`은 버전)에 담고, 요약에 "On PyPI's index now, that is pypi:numpy 2.5.5."처럼 덧붙입니다(2026년 12월 기준 numpy는 Python 3.13에서 2.5.5, Python 3.8에서 1.24.4). 파일 목록은 `pypi_index_files` 보조 조회(역할 `declaring`)로 기록되고, 읽지 못하면(예: 5 MiB를 넘는 grpcio) 이 알림은 붙지 않습니다.

`get_compatibility_context`에서 릴리스 메타데이터를 읽었지만 아무 제약도 없으면(`evidence_not_found`), 요약 끝에 비어 있는 필드를 적어 "읽지 못함"과 구분합니다. npm은 "Its npm manifest lists no dependencies, peerDependencies, optionalDependencies or engines.node range.", PyPI는 "Its PyPI metadata lists no Requires-Python and no Requires-Dist."입니다(예: lodash 4.17.21). 이 판단은 제약 목록이 아니라 필드 자체를 보고 내립니다. 그래서 다른 패키지를 별칭으로만 설치하는 npm 릴리스나, PyPI가 의존성 목록을 기록하지 않은 경우(`requires_dist`가 `null`)에는 비어 있다고 쓰지 않습니다.

`get_compatibility_context`는 PyPI 릴리스에 대해 yank되지 않은 wheel이 어느 CPython 버전용으로 빌드됐는지도 알려 줍니다. `notices`에 `wheels_built_for_cpython`(소스 배포판도 있음) 또는 `wheels_built_for_cpython_only`(소스 배포판 없음)를 붙이고, `detail`에 `3.9, 3.10, 3.11, 3.12`처럼 버전을 적습니다. `cp39-abi3`처럼 이후 버전에도 맞는 태그는 `3.9+`로 적습니다. 요약 끝에는 "Its wheels are built for CPython 3.9, 3.10, 3.11 and 3.12 on at least one platform; other CPython versions build it from the source distribution."처럼 덧붙입니다. 플랫폼 태그는 보지 않으므로 "at least one platform"이라고 적습니다. yank된 소스 배포판도 정확한 버전 지정 설치에서는 빌드에 쓰이므로 소스 배포판으로 칩니다. 선언된 제약이 하나도 없는 릴리스에도 붙입니다. `py3-none` 같은 순수 Python wheel만 있거나 wheel이 없는 릴리스에는 붙이지 않습니다. PyPI 대상의 `environment`가 CPython 라인을 밝히면, PyPI 쌍과 같은 규칙(밝힌 운영체제·아키텍처 포함)으로 그 환경용 wheel이 없는지도 확인해 `no_wheel_for_environment`(소스 배포본으로 빌드) 또는 `no_distribution_for_environment`(설치할 파일 없음) 알림과 요약 문장을 붙입니다. 예: triton 3.1.0을 `{"python_version": "3.12", "platform_system": "Windows"}`로 물으면 "None of its wheels is built for the stated CPython 3.12 on Windows, and no source distribution is published, so pip cannot install it there." Requires-Python이 이미 그 Python을 배제하면 그 알림만 붙입니다.

npm 릴리스가 `package.json`의 `os`·`cpu`·`libc`로 설치할 수 있는 플랫폼을 제한하면, `get_compatibility_context`는 `notices`에 `platform_restricted`를 붙이고 `detail`에 `os: linux; cpu: x64; libc: musl`처럼 제한하는 항목만 적습니다. npm은 다른 플랫폼에서 이 릴리스를 직접 설치하려 하면 `EBADPLATFORM`으로 거부하고, optional 의존성이면 건너뜁니다. 요약 끝에는 "Its manifest limits installation to os darwin; npm refuses to install it on other platforms, and skips it when it is an optional dependency."처럼 덧붙입니다. npm처럼 문자열 하나는 항목 하나로, `["any"]`는 제한 없음으로 읽고, `!win32` 같은 부정 항목은 "os other than win32"로 적습니다. 같은 이름이 일반 항목과 부정 항목에 함께 있으면 npm처럼 부정 항목이 이깁니다. `libc`는 `["any"]`여도 npm이 C 라이브러리를 감지하는 Linux에서만 통과하므로 `libc: any`("Linux with any libc")로 남깁니다. 플랫폼 이름 형태가 아닌 항목은 버립니다. 예를 들어 fsevents 2.3.3은 `os: darwin`, @rollup/rollup-linux-x64-musl 4.28.0은 `os: linux; cpu: x64; libc: musl`입니다.

`check_compatibility`에서도 판정 대상(두 번째로 평가되는 쪽, 보통 `counterpart`)인 npm 릴리스가 이렇게 플랫폼을 제한하면, 판정은 그대로 두고 `notices`에 `counterpart_platform_restricted`와 같은 `detail`·근거를 붙인 뒤 요약 끝에 "npm:@esbuild/linux-x64 0.24.0 installs only on os linux and cpu x64; npm refuses it on other platforms, and skips it when it is an optional dependency."처럼 적습니다. 예를 들어 chokidar 3.6.0 × fsevents 2.3.3은 `supported`이지만 fsevents가 macOS에서만 설치된다는 사실이 함께 나옵니다.

npm 대상에도 `environment`로 설치할 플랫폼을 적을 수 있습니다. 키는 npm의 `--os`·`--cpu`·`--libc`와 같은 `os`·`cpu`·`libc`이고, 값은 Node의 `process.platform`·`process.arch` 이름(`linux`·`darwin`·`win32`, `x64`·`arm64` 등)과 `glibc`·`musl`입니다. 예: `"environment": {"os": "linux", "cpu": "x64"}`. 적은 플랫폼이 릴리스의 `os`·`cpu`·`libc`에 맞지 않으면 npm-install-checks의 `checkPlatform`처럼 판단해, `get_compatibility_context`는 `platform_excludes_environment`, `check_compatibility`는 판정하는 쪽에 `subject_platform_excludes_environment`, 판정 대상에 `counterpart_platform_excludes_environment` 알림(`detail`은 제한 항목)과 요약 문장을 붙입니다. 예: fsevents 2.3.3을 `{"os": "linux"}`로 물으면 "… The stated platform, os linux, is not one of them." npm처럼 `libc` 제한은 Linux가 아닌 운영체제에서 항상 맞지 않는 것으로 보고, 판단에 필요한 항목을 적지 않았으면 알림을 붙이지 않습니다. 판정은 바꾸지 않습니다.

npm × `runtime:node`에서 npm 대상의 `environment`가 `os`를 밝히면, nodejs.org 릴리스 목록(`dist/index.json`)의 `files`로 그 Node.js 릴리스에 그 플랫폼용 공식 빌드가 있는지도 확인합니다. 없으면 판정은 그대로 두고 `runtime_no_build_for_environment` 알림(`detail`은 공식 빌드가 있는 플랫폼, 근거는 nodejs.org 릴리스 목록)과 요약 문장 "nodejs.org publishes no official build of runtime:node 15.14.0 for the stated platform, os darwin and cpu arm64."를 붙입니다. 예: Node.js 16.0.0 이전에는 `osx-arm64` 빌드가 없고, Node.js 24부터는 32비트 Windows(`win32`·`ia32`) 빌드가 없습니다. `cpu`를 적지 않으면 그 운영체제용 빌드가 하나라도 있으면 맞는 것으로 보고, Linux에서 `libc: musl`을 적으면 `linux-*-musl` 빌드만 셉니다. 릴리스 목록에 `files`가 없거나 읽을 수 없으면 알림을 붙이지 않습니다.

`check_compatibility`의 답이 `supported`인데 런타임 릴리스 라인이 지원 일정을 읽은 시점에 이미 지원 종료일(EOL)을 지났다면, 판정은 그대로 두고 `notices`에 `runtime_end_of_life`(`detail`은 `2025-04-30`처럼 그 날짜)를 붙인 뒤 요약 끝에 "runtime:node 18.20.0's release line reached end of life on 2025-04-30, so its maintainers no longer publish fixes for it."를 적습니다(예: vite 6.0.3 × Node.js 18.20.0). 범위가 그 런타임을 받아들인다는 답은 맞지만, 그 런타임 라인은 더 이상 갱신되지 않기 때문입니다. `unsupported`나 `unknown`에는 붙이지 않습니다. 패키지 게시 전에 이미 지원이 끝난 경우는 `stale_lower_bound`가 따로 설명합니다.

답이 `unsupported`이면 판정 근거가 된 범위를 모두 만족하는 판정 대상의 최신 정식 릴리스를 `newest_admitted` 알림(`detail`은 버전, 근거는 그 범위)에 담고, 요약 끝에 "The newest pypi:asgiref release that pypi:django 5.1.4's range admits is 3.14.0."처럼 적습니다(예: django 5.1.4 × asgiref 3.6.0, react-dom 18.3.1 × react 17.0.2는 18.3.1, numpy 1.26.4 × Python 3.13.0은 3.12.0). 다음에 시도할 릴리스를 바로 알려 주려는 것입니다. 이 서버가 `supported`라고 답할 릴리스만 고릅니다. 원래 버전이 어긴 범위만이 아니라 판정하는 릴리스가 그 패키지·런타임에 건 범위를 모두 만족해야 하고, 그중 위가 닫힌 범위가 받아들이거나, 판정하는 릴리스보다 먼저 나온 릴리스여야 합니다(`>=1.26.0`처럼 위가 열린 범위만 있을 때). 런타임은 지원 일정 규칙도 함께 따지므로 열린 범위만 있으면 붙이지 않습니다. 버전 목록은 PyPI는 프로젝트 상태를 읽는 simple index의 PEP 700 `versions`(epoch과 상관없이), 런타임은 이미 읽은 공식 인덱스이고, npm은 packument를 이때 읽어 `npm_publish_time` 보조 조회로 기록합니다. 열린 범위면 판정하는 npm 릴리스의 게시 시점도 packument에서 읽습니다. PyPI의 `versions`에는 날짜가 없으므로, 열린 범위가 있을 때만 같은 simple index의 파일 목록(`files`)을 읽어 각 버전을 wheel·sdist 파일 이름과 가장 이른 `upload-time`으로 날짜를 정하고 `pypi_index_files` 보조 조회로 기록합니다. 예: flask 3.1.0(2024년 11월 게시) × werkzeug 2.3.8은 3.1.3, pandas 2.2.3 × numpy 1.21.0은 2.1.1. 날짜를 정하지 못한 버전은 닫힌 범위로만 고를 수 있고, 파일 목록이 값 하나의 상한(5 MiB)을 넘으면(예: grpcio) 조회가 실패로 기록되고 열린 범위만으로는 이 알림을 붙이지 않습니다. 프리릴리스와 dev 릴리스는 고르지 않습니다. pip은 고정하지 않은 yank 릴리스를, npm은 범위 안에 다른 릴리스가 있으면 deprecated 릴리스를 건너뛰므로, 후보 릴리스의 레지스트리 문서를 최신 것부터 최대 세 개까지 읽어(`pypi_json`·`npm_registry` 보조 조회) yank나 deprecated가 아닌 첫 릴리스를 고릅니다. 예: eslint-plugin-react 7.37.2 × eslint 2.0.0은 9.39.5·9.39.4·9.39.3이 모두 deprecated라서 그대로 가장 최신인 9.39.5를 안내합니다. 이처럼 읽은 후보가 모두 철회됐거나 문서를 읽지 못하면 가장 최신 후보를 안내하며, 그 릴리스로 다시 물으면 철회 알림이 함께 나옵니다.

npm 패키지가 상대 패키지를 별칭으로도 설치하면(`"string-width-cjs": "npm:string-width@^4.2.0"`처럼) 판정은 상대 패키지 자신의 이름에 대한 선언으로만 내리고, `notices`에 `counterpart_installed_under_alias`와 그 선언을 근거로 붙입니다. 별칭으로 받은 사본은 별도 폴더에 설치되어 그 별칭으로만 쓰이므로, 상대 이름에 대한 요구를 대신하지 않습니다. 예를 들어 @isaacs/cliui 8.0.2 × string-width 4.2.3은 `string-width`에 대한 `^5.1.2` 때문에 `unsupported`이고, 4.x가 별칭으로 함께 설치된다는 사실을 요약 끝에 적습니다.

npm 패키지가 상대 패키지를 `peerDependenciesMeta`에서만 optional 피어로 적고 `peerDependencies`에는 범위를 적지 않았다면, npm은 그 이름으로 어떤 버전도 확인하지 않습니다. 이 경우 판정은 그대로 `no_declared_relationship`이지만, `notices`에 `counterpart_optional_peer_without_range`와 그 항목을 근거로 붙이고 요약 끝에도 적습니다. 예를 들어 typescript-eslint 8.15.0은 typescript를 이렇게 적어 두어서, typescript 5.7.2와 비교하면 이 알림이 붙습니다.

npm 패키지가 상대 패키지를 `devDependencies`에만 적었다면, npm은 그 패키지 자신을 개발할 때(그 패키지 폴더에서 `npm install`을 할 때)만 설치하고, 그 패키지를 의존성으로 받는 프로젝트에는 설치하지 않습니다. 그래서 그 범위는 설치 조건이 아니며 판정은 그대로 `no_declared_relationship`입니다. 대신 `notices`에 `counterpart_dev_dependency`를 붙이고 `detail`에 게시자가 적은 범위를, 근거로 그 항목을 함께 돌려주며 요약 끝에도 적습니다. 게시자가 어떤 버전으로 개발했는지는 알 수 있지만 요구 사항은 아니라는 뜻입니다. 예를 들어 express 4.21.0은 mocha를 이렇게 적어 두어서, mocha 10.7.3과 비교하면 이 알림이 붙습니다. 같은 이름이 `peerDependencies` 등에도 있으면 그 선언으로 판정하고 이 알림은 붙이지 않습니다. 다른 패키지를 그 이름으로 설치하는 별칭 항목은 읽지 않습니다.

npm 패키지가 상대 패키지를 `bundleDependencies`(또는 `bundledDependencies`)로 자기 tarball에 넣어 배포하면, npm은 범위를 레지스트리에서 해석하지 않고 게시 시점에 함께 넣은 복사본을 설치합니다. 이때 판정은 선언된 범위로 그대로 내리고, `notices`에 `counterpart_bundled`와 그 근거를 붙인 뒤 요약 끝에도 적습니다. 예를 들어 npm 10.9.0은 semver를 번들하므로, semver 6.3.1과 비교하면 `unsupported`와 함께 이 알림이 붙습니다. `get_compatibility_context`에서도 그런 의존성의 제약은 범위를 그대로 두고, `explanation`에 번들 복사본이 설치된다는 문장을 덧붙이며 `bundleDependencies` 근거를 `evidence_ids`에 함께 담습니다.

npm은 범위가 같은 `major.minor.patch`의 프리릴리스를 직접 적지 않으면 프리릴리스를 범위에 맞추지 않습니다. 그래서 `>=1.0.0`도 `2.0.0-beta.1`을 거부합니다. 판정은 npm 동작대로 `unsupported`로 두되, 판정이 인용한 모든 범위가 번호로는 그 프리릴리스와 그 앞의 정식 릴리스(`2.0.0`)를 함께 담고 있어 거부 이유가 이 규칙뿐일 때만 `notices`에 `counterpart_prerelease_excluded`를 붙이고 요약 끝에도 적습니다. `^19.0.0`과 `19.0.0-rc.1`처럼 번호로도 범위 밖이면 붙이지 않습니다. 예를 들어 ts-api-utils 2.0.0(`>=4.8.4`)과 typescript 5.8.0-beta를 비교하면 이 알림이 붙습니다.

npm은 `peerDependencies`만 프로젝트와 같은 복사본을 쓰게 하고, `dependencies`·`optionalDependencies`의 범위는 그 패키지 혼자를 위해 해석합니다. 그래서 일반 의존성 범위가 상대 버전을 배제해도, 프로젝트는 그 버전을 그대로 쓰고 npm은 범위에 맞는 다른 복사본을 그 패키지 아래에 따로 설치합니다. 판정은 선언된 범위대로 `unsupported`로 두되, 판정이 인용한 범위가 모두 범위가 있는 일반 의존성일 때 `notices`에 `counterpart_nested_copy`를 붙이고 요약 끝에도 적습니다. 피어 충돌은 npm이 실제로 설치를 거부하므로 이 알림 대신 `counterpart_peer_conflict`를 붙이고, 요약 끝에 "npm 7 and later stop the install with ERESOLVE when the project depends on … directly, unless --legacy-peer-deps or --force is set."를 적습니다(예: next 15.0.3 × react 19.0.0). npm은 설치된 optional 피어도 범위를 확인하므로 optional 피어에도 붙입니다. 두 알림 모두 번들(`counterpart_bundled`)이나 별칭 설치(`counterpart_installed_under_alias`)처럼 어떤 복사본이 쓰이는지 이미 알려 주는 알림이 있을 때도 붙이지 않습니다. 예를 들어 express 4.21.0(`debug: 2.6.9`)과 debug 4.3.4를 비교하면 이 알림이 붙습니다. `get_compatibility_context`도 제약의 `explanation`에 그 제약이 어느 항목에서 왔고 설치 도구가 어떻게 다루는지 적습니다. npm 일반 의존성("npm installs a copy within this range for this package…")과 피어("the package uses the copy installed beside it…"), `engines.node`(npm은 경고만 하고 `engine-strict`가 아니면 설치), PyPI `Requires-Dist`(환경 전체가 한 복사본을 공유), `Requires-Python`(범위 밖 Python에는 pip가 설치하지 않음)을 구분합니다. PyPI는 환경 하나에 배포판 복사본을 하나만 두므로, PyPI 패키지 × PyPI 패키지에서 판정이 인용한 범위가 모두 `Requires-Dist`일 때 `unsupported`이면 `counterpart_resolution_conflict`를 붙이고 요약 끝에 "pip and uv cannot install … together …; pip 20.3 and later stop with ResolutionImpossible."을 적습니다(예: tensorflow 2.18.0 × numpy 2.1.0). extra나 환경 조건 때문에 `unknown`인 경우에는 붙이지 않습니다.

**3. 프로젝트 전체의 설치 가능성을 계산하는 의존성 해결 도구(resolver)를 대체하지 않습니다.** 서버는 첫 번째 입력인 `subject`가 두 번째 입력에 대해 선언한 **직접 버전 제약**만 확인합니다. 서버는 하위 의존성을 따라가거나, 버전 범위에서 설치할 버전을 고르거나, 여러 패키지의 버전 충돌을 해결하지 않습니다. **이 서버의 역할은 의존성 해결이 아니라 선언된 조건과 근거를 설명하는 것입니다.**

**4. 근거가 충분하지 않으면 `unknown`이 자주 나옵니다.** 버전 제약에 상한이 없거나, PyPI 분류 항목 같은 간접적인 긍정 신호만 있거나, 특정 운영체제·Python 버전 등에서만 적용되는 환경 조건(marker)이 붙어 있거나, 두 값의 버전 체계가 달라 비교할 수 없으면 `unknown`이 될 수 있습니다. 최신 Python과 임의의 패키지를 비교하는 질문도 공식 지원 근거가 없으면 `unknown`이 될 수 있습니다. npm의 exact-version 문서에는 게시 시점이 없으므로, 판정이 출시 순서에만 달려 있을 때만 패키지 전체 문서(packument)의 `time` 항목을 추가로 읽습니다. 이 조회는 보조 조회이며 `sources_checked`에 `npm_publish_time`으로 표시됩니다. 예를 들어 `engines.node: ">= 0.10.0"`을 적은 express 4.21.0(2024년 9월 게시)은 그보다 먼저 나왔고 그때 지원이 끝나지 않은 Node.js 20.0.0에 대해 `supported`이고, 그 뒤에 나온 Node.js 22.17.0에 대해서는 `open_upper_bound`, 게시 전에 이미 지원이 끝난 Node.js 16.0.0에 대해서는 `stale_lower_bound`로 `unknown`입니다. 패키지 전체 문서는 릴리스가 쌓일수록 커지므로(react 7 MiB, typescript 16 MiB, vite 37 MiB), 이 조회에만 별도 응답 크기 상한(48 MiB)을 두고 최상위의 `name`과 `time`만 파싱합니다. 나머지는 문자열과 괄호만 따라가며 객체로 만들지 않고 건너뛰므로 추가 메모리는 거의 없고, 남기는 값 하나는 다른 문서와 같은 5 MiB를 넘을 수 없습니다. 그래서 react-router-dom 6.27.0 × react 18.3.1이나 typescript 5.6.3 × Node.js 20.11.0도 `supported`로 판정됩니다. 문서가 이 상한을 넘거나 조회에 실패하면 `decision_causes`의 `release_order_unavailable`과 함께 `unknown`입니다. 이 원인은 해당 근거를 가리키므로, 게시자가 적은 원래 범위는 `evidence`의 `expression`에서 확인할 수 있습니다. `unknown` 응답은 **선언된 설치 조건을 만족한다는 사실과 해당 버전을 공식 지원한다고 확인할 근거가 없다는 사실을 구분해서** 전달합니다.

**5. 사용자의 코드베이스와 설치 환경을 검사하지 않습니다.** 서버는 저장소 경로나 설치 버전을 고정한 lockfile을 입력받지 않으므로 "사용자의 프로젝트 전체가 호환된다"고 판정할 수 없습니다. 운영체제나 Python 버전처럼 환경 조건(marker)의 참·거짓을 정하는 값은 호출자가 `extras`와 `environment`로 밝힌 것만 씁니다. 밝히지 않은 값은 서버가 실행 중인 환경에서 읽지 않으며, 그 값에 달린 조건은 임의로 참이라고 가정하지 않습니다. 프로젝트와 실행 환경을 함께 고려한 최종 판단은 이 서버의 응답을 사용하는 MCP 클라이언트가 담당해야 합니다.

**6. 가져온 자료가 사실인지, 최신인지까지는 보증하지 못합니다.** 레지스트리 메타데이터가 정확한지, 공식 문서가 그사이 갱신되었는지는 서버가 알 수 없습니다. 서버는 무엇을 언제 조회했고 조회 결과가 어땠는지 기록하여 사용자가 판단 근거를 다시 확인할 수 있게 합니다.

**7. 서버는 분석 결과를 바탕으로 프로젝트를 변경하지 않습니다.** 서버는 코드베이스 분석, 패키지 설치·업그레이드, 코드 수정, 설치 버전 결정을 하지 않습니다. `newest_in_line`(없는 버전을 물었을 때 같은 라인의 최신 정식 릴리스)과 `newest_admitted`(`unsupported`일 때 선언된 범위를 모두 만족하는 최신 정식 릴리스)는 이미 읽은 버전 목록과 범위에서 나온 사실이고, 보안 문제나 프로젝트의 다른 의존성은 따지지 않으므로 "이 버전을 쓰라"는 추천이 아닙니다. 어느 버전을 설치할지는 호출하는 쪽이 정합니다. 서버는 요청을 처리하는 동안 언어 모델이나 다른 MCP 서버도 호출하지 않습니다.

---

## 기여

이슈와 Pull Request를 환영합니다. 판정 규칙과 응답 형식을 바꾸는 변경은 그 이유를 함께 설명해 주십시오. 조회 대상 주소 목록을 넓히는 변경은 서버가 사실로 받아들이는 자료의 범위를 넓히는 일이므로, 해당 주소가 그 정보의 공식 게시처인 이유를 함께 적어야 합니다.

```bash
git clone https://github.com/dongju93/dependency-compat-mcp.git
cd dependency-compat-mcp && uv sync && uv run pytest
```

## 라이선스

MIT 라이선스로 배포합니다. 전문은 [LICENSE](LICENSE)에 있습니다.
