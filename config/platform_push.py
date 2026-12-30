"""账号管理平台的资料同步配置。"""
from config.env_loader import apply_env_overrides

# 控制已有账号资料的自动补全及队列恢复，默认关闭。
GPT_ASSET_PUSH_ENABLED: bool = False

# 填管理服务基址，路径由服务层追加。专用 Token 只在本地 .env 中配置。
GPT_ASSET_PUSH_BASE_URL: str = ""
GPT_ASSET_PUSH_TOKEN: str = ""
GPT_ASSET_PUSH_TIMEOUT: int = 15

# registration_source 是账号的注册渠道，source 是发送请求的系统标识。
GPT_ASSET_REGISTRATION_SOURCE: str = ""
GPT_ASSET_PUSH_SOURCE: str = "turb-gpt-free-register"

apply_env_overrides(globals())
