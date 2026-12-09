# 把装回的旧版完整曲线库种子放到本目录：seed_library.json
#
# 格式：
# {
#   "version": 0,
#   "library": {
#     "P-101": {"curve_id": "C-001", "kind": "temperature", "points": [[0, 20.0], [1, 21.5]]}
#   }
# }
#
# 可直接用样例生成器产出：
#   python3 samples/generate_samples.py
#   cp samples/generated/seed_library.json seed/
#
# 仅首次启动（数据卷未初始化）时生效；之后修改本文件不会覆盖已发布版本。
