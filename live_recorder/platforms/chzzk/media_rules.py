"""치지직 다시보기·클립을 받을 때 공용 수신부(`downloads.media.configure`)에 넘기는 네이버 CDN의 규칙.

다시보기 확장과 클립 확장이 같은 값을 쓴다. 공용 수신부는 이 값을 모르고, 받은 것만 따른다.
"""

ALLOWED_HOSTS = ("naver.com", "pstatic.net", "akamaized.net", "navercdn.com", "navercorp.com")
SIGNED_QUERY = ("_lsu_sa_",)  # 조각에 물려줄 서명 질의
UNCHECKED_HOSTS = ("pstatic.net",)  # 검사 함수를 주지 않은 전송 호출에서 받을 호스트
LABEL_NAMESPACE = "urn:naver:vod:2020"  # 재생 정보 XML의 Label
