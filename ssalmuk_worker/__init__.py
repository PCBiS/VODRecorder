"""시청 작업기(별도 컨테이너). 녹화기 확장과는 /watchq 폴더 규약(protocol.py)으로만 주고받는다.

이 파일은 다른 모듈을 import하지 않는다(녹화기 이미지에 규약 모듈과 함께 들어갈 수 있게).
"""

__version__ = "0.4.1"  # 녹화기 판과 같은 값
PROTOCOL = 2  # protocol.VERSION과 같은 값(시험이 본다)
