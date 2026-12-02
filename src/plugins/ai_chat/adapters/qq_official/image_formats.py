"""QQ outbound format and size policy, and native file type mapping."""

MAX_IMAGE_BYTES = 10 * 1024 * 1024
IMAGE_MIMES = frozenset({'image/png', 'image/jpeg', 'image/gif'})
ALL_ARTIFACT_MIMES = IMAGE_MIMES | {'application/pdf', 'application/zip'}


def file_type_for_mime(mime):
    return 1 if mime.startswith('image/') else 4
