# 상품 리뷰 큐

이 폴더에 글 패키지(`<id>.json`)를 push하면 `NAVER BLOG | 상품 리뷰 큐 발행`
액션이 자동으로 실행되어 미처리 패키지 중 가장 오래된 파일명 1개를 네이버
블로그 **'상품 리뷰'** 카테고리에 발행합니다. 형식은 `queue/` 패키지와
같습니다(제목 + text/image 블록, 사진은 `data_base64` 내장 또는
`review-queue/assets/` 파일). 영수증은 `state/naver_review_queue.json`에
남고, 같은 id는 재발행되지 않으며, inflight면 자동 재시도 없이 멈춥니다.

사진은 AI 생성 이미지가 아니라 실제 제품·매장·먹방 캡처 같은 사실성
사진을 씁니다.
