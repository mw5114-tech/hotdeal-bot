# 네이버 블로그 큐 발행

`queue/<id>.json` 패키지를 main에 push하면 `NAVER BLOG | 큐 발행` 워크플로가
자동 실행되어 미처리 패키지 중 가장 오래된 파일명 1개를 네이버 블로그
'오늘의 이슈' 카테고리에 발행한다. 수동 실행(workflow_dispatch)도 가능하며
`check` 모드는 발행 없이 패키지만 검증한다.

## 패키지 형식

```json
{
  "title": "글 제목 (88자 이내)",
  "blocks": [
    {"kind": "image", "file": "queue/assets/<id>-1.jpg"},
    {"kind": "text", "text": "본문 문단"},
    {"kind": "text", "text": "굵은 문단", "bold": true}
  ]
}
```

- `<id>`는 파일명 stem, 영문/숫자/`.`/`_`/`-`만 허용.
- 사진은 URL이 아니라 파일 자체를 `queue/assets/`에 커밋한다
  (jpg/png/webp, 장당 2.5MB 이하, 최대 12장).
- 본문 텍스트 합계 15,000자 이하, 블록 최대 100개.
- 발행 영수증은 `state/naver_queue.json`에 기록되며 같은 id는 재발행되지 않는다.
- 발행 도중 불확실 상태(inflight)가 남으면 자동 재시도하지 않고 멈춘다.
  블로그에서 실제 발행 여부를 확인한 뒤 상태를 수동으로 정리해야 한다.
- 네이버 일일 한도에 걸리면 패키지는 큐에 남고 다음 실행 때 다시 시도한다.
