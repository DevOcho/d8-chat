"""iPhone photos are kept as JPEGs and videos are accepted, on both the web and
the mobile upload."""

import io

import pillow_heif
import pytest
from PIL import Image

from app.blueprints.api_v1 import generate_api_token
from app.models import UploadedFile

ON_ITS_SIDE = 6
MP4 = b"\0\0\0\x18ftypmp42\0\0\2\0mp42mp41\0\0\0\x08free"
MOV = b"\0\0\0\x14ftypqt  \0\0\2\0qt  \0\0\0\x08free"


def _heic():
    exif = Image.Exif()
    exif[0x0112] = ON_ITS_SIDE
    exif[0x010F] = "PhoneMaker"
    out = io.BytesIO()
    pillow_heif.from_pillow(Image.new("RGB", (400, 200), "red")).save(
        out, exif=exif.tobytes()
    )
    return out.getvalue()


@pytest.fixture
def stored(mocker):
    """What was put in storage: name -> (content type, bytes)."""
    kept = {}

    def keep(object_name, file_path, content_type):
        with open(file_path, "rb") as file:
            kept[object_name] = (content_type, file.read())
        return True

    mocker.patch("app.services.minio_service.upload_file", side_effect=keep)
    mocker.patch(
        "app.services.minio_service.get_presigned_url", return_value="http://files/x"
    )
    return kept


@pytest.fixture(params=["web", "mobile"])
def upload(request, client):
    def send(name, data):
        form = {"file": (io.BytesIO(data), name)}
        if request.param == "web":
            with client.session_transaction() as session:
                session["user_id"] = 1
            return client.post("/files/upload", data=form)
        return client.post(
            "/api/v1/files/upload",
            data=form,
            headers={"Authorization": f"Bearer {generate_api_token(1)}"},
        )

    return send


def test_an_iphone_photo_becomes_an_upright_jpeg(upload, stored):
    assert upload("IMG_1.HEIC", _heic()).status_code == 201
    file = UploadedFile.get()
    assert (file.original_filename, file.mime_type) == ("IMG_1.jpg", "image/jpeg")
    assert (file.width, file.height) == (200, 400)
    content_type, data = stored[file.stored_filename]
    assert content_type == "image/jpeg"
    assert file.stored_filename.endswith(".jpg")
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "JPEG"
        assert not image.getexif()
    assert b"PhoneMaker" not in data


def test_a_broken_iphone_photo_is_refused(upload, stored):
    res = upload("IMG_2.heic", _heic()[:300])
    assert res.status_code == 400
    assert res.get_json()["error"] == "That photo couldn't be read."
    assert not stored


@pytest.mark.parametrize(
    "name, data, mime",
    [("clip.mp4", MP4, "video/mp4"), ("IMG_3.MOV", MOV, "video/quicktime")],
)
def test_a_video_is_kept_as_it_is(upload, stored, name, data, mime):
    assert upload(name, data).status_code == 201
    file = UploadedFile.get()
    assert (file.original_filename, file.mime_type) == (name, mime)
    assert stored[file.stored_filename] == (mime, data)


def test_a_program_named_as_a_video_is_refused(upload, stored):
    assert upload("clip.mp4", b"MZ\x90\0" + b"\0" * 200).status_code == 400
    assert not stored
