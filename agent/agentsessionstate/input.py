from dataclasses import dataclass


MAX_IMAGES = 8


@dataclass(frozen=True)
class UserInput:
    text: str = ""
    images: tuple[str, ...] = ()
    client_message_id: str | None = None  # Only normal Web sends have this receipt ID.

    videos: tuple[str, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "images", tuple(self.images))
        if not isinstance(self.text, str) or any(not isinstance(image, str) or not image for image in self.images):
            raise ValueError("无效的消息或图片引用")
        object.__setattr__(self, "videos", tuple(self.videos))
        if (any(not isinstance(video, str) or not video for video in self.videos)
                or len(set(self.videos)) != len(self.videos)):
            raise ValueError("无效或重复的视频附件引用")
        if not self.text.strip() and not self.images and not self.videos:
            raise ValueError("消息需要包含文字、图片或视频")
        if len(self.images) > MAX_IMAGES or len(set(self.images)) != len(self.images):
            raise ValueError("每条消息最多包含 8 张图片，不能重复")


def normalize_input(value: str | UserInput) -> UserInput:
    return value if isinstance(value, UserInput) else UserInput(text=value)
