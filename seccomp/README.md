# 시청 작업기의 seccomp 프로필

[compose.watch.yaml](../compose.watch.yaml)의 시청 작업기는 Chrome을 샌드박스를 켠 채 띄웁니다. Docker 기본 seccomp 프로필은 `CAP_SYS_ADMIN`이 없는 컨테이너가 새 네임스페이스를 만드는 것을 막으므로, 권한을 모두 뺀 작업기에서는 Chrome 샌드박스가 뜨지 않습니다. `chrome-docker.json`은 Docker 기본 프로필 맨 끝에 다음 규칙 하나만 더한 파일입니다.

```json
{"names": ["chroot", "clone", "unshare"], "action": "SCMP_ACT_ALLOW"}
```

- 이 규칙으로 작업기의 권한 없는 사용자도 새 user namespace를 만들 수 있게 됩니다. 비특권 user namespace는 커널 취약점이 자주 나온 곳이므로 호스트 커널을 최신으로 유지해 주십시오.
- `mount`, `setns`, `pivot_root` 등 Docker 기본 프로필이 막는 나머지 호출은 그대로 막힙니다.
- 샌드박스가 뜨지 않는다고 `privileged`, `cap_add`, `seccomp=unconfined`, root 실행으로 바꾸지 마십시오. 작업기는 샌드박스가 확인되지 않으면 방송을 열지 않습니다.
- Podman에서는 이 파일을 쓰지 않습니다. [compose.watch.podman.yaml](../compose.watch.podman.yaml)을 쓰십시오.

## 만든 곳

- 기준: moby/profiles 저장소 커밋 `9ee3204f0d0cfa19ca2c6a7b0fcf5a2b353954ae`의 `seccomp/default.json`, SHA-256 `3320527d4568265ac97a077609b1bfd4cfd0d789eeb9239b7e094b1526675406`
- 결과: `chrome-docker.json`, SHA-256 `64a40c2fc53192f7a271e590e86a24287fc6be2438113dd3d43ce20eea5aecdf`

## 라이선스

`chrome-docker.json`은 moby 프로젝트의 Docker 기본 seccomp 프로필을 고친 파일입니다. 고친 곳은 위 규칙 하나입니다. 이 파일에는 저장소의 Unlicense가 아니라 [Apache License 2.0](LICENSE-Apache-2.0)이 적용됩니다.
