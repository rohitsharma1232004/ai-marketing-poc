'''Small, provider-isolated Canva Connect API client and mapping helpers.

Canva is optional at runtime.  The application keeps content approval and
creative provenance in CampaignStore; this module only creates Canva drafts and
downloads an explicitly requested export.
'''

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests

CANVA_API_BASE_URL = 'https://api.canva.com/rest/v1'
CANVA_OAUTH_AUTHORIZE_URL = 'https://www.canva.com/api/oauth/authorize'
CANVA_OAUTH_TOKEN_URL = 'https://api.canva.com/rest/v1/oauth/token'
CANVA_DEFAULT_SCOPES = (
    'design:content:read',
    'design:content:write',
    'design:meta:read',
    'brandtemplate:meta:read',
    'brandtemplate:content:read',
    'asset:read',
    'asset:write',
    'profile:read',
)
CANVA_MAX_DOWNLOAD_BYTES = 12 * 1024 * 1024
CANVA_JOB_SUCCESS = 'success'
CANVA_JOB_FAILURE = 'failed'


class CanvaConnectError(RuntimeError):
    '''A bounded, user-safe Canva API error.'''

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str = 'CANVA_API_ERROR',
        request_id: str = '',
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.request_id = request_id
        self.payload = dict(payload or {})


@dataclass(frozen=True)
class CanvaOAuthConfig:
    client_id: str
    client_secret: str
    redirect_uri: str
    scopes: tuple[str, ...] = CANVA_DEFAULT_SCOPES

    def validate(self) -> 'CanvaOAuthConfig':
        if not self.client_id.strip():
            raise ValueError('CANVA_CLIENT_ID is required.')
        if not self.client_secret.strip():
            raise ValueError('CANVA_CLIENT_SECRET is required on the server.')
        if not self.redirect_uri.startswith('http'):
            raise ValueError('CANVA_REDIRECT_URI must be an absolute URL.')
        if not self.scopes:
            raise ValueError('At least one Canva OAuth scope is required.')
        return self


def generate_pkce_pair() -> tuple[str, str]:
    '''Return a verifier and S256 challenge for Canva OAuth PKCE.'''

    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    challenge = base64.urlsafe_b64encode(digest).decode('ascii').rstrip('=')
    return verifier, challenge


def build_authorization_url(
    config: CanvaOAuthConfig,
    *,
    state: str,
    code_challenge: str,
) -> str:
    config.validate()
    if not state.strip() or not code_challenge.strip():
        raise ValueError('OAuth state and code challenge are required.')
    query = urlencode(
        {
            'response_type': 'code',
            'client_id': config.client_id,
            'redirect_uri': config.redirect_uri,
            'scope': ' '.join(config.scopes),
            'state': state,
            'code_challenge': code_challenge,
            'code_challenge_method': 'S256',
        }
    )
    return f'{CANVA_OAUTH_AUTHORIZE_URL}?{query}'


def _validate_token_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    access_token = str(payload.get('access_token') or '').strip()
    if not access_token:
        raise CanvaConnectError('Canva did not return an access token.')
    result = {
        'access_token': access_token,
        'refresh_token': str(payload.get('refresh_token') or '').strip(),
        'token_type': str(payload.get('token_type') or 'Bearer').strip(),
        'expires_in': int(payload.get('expires_in') or 0),
    }
    result['expires_at'] = time.time() + result['expires_in']
    if not result['refresh_token']:
        result.pop('refresh_token')
    return result


def _token_request(
    config: CanvaOAuthConfig,
    data: Mapping[str, Any],
    *,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    client = session or requests.Session()
    try:
        response = client.post(
            CANVA_OAUTH_TOKEN_URL,
            data=dict(data),
            auth=(config.client_id, config.client_secret),
            headers={'Accept': 'application/json'},
            timeout=(5, 30),
        )
    except requests.RequestException as error:
        raise CanvaConnectError(
            'Canva OAuth could not be reached.',
            code='CANVA_OAUTH_NETWORK_ERROR',
        ) from error
    try:
        payload = response.json()
    except ValueError:
        payload = {'message': response.text[:500]}
    if response.status_code >= 400:
        raise CanvaConnectError(
            str(payload.get('error_description') or payload.get('message') or 'Canva OAuth failed.'),
            status_code=response.status_code,
            code=str(payload.get('error') or 'CANVA_OAUTH_ERROR'),
            payload=payload if isinstance(payload, Mapping) else {},
        )
    if not isinstance(payload, Mapping):
        raise CanvaConnectError('Canva OAuth returned an invalid response.')
    return _validate_token_payload(payload)


def exchange_authorization_code(
    config: CanvaOAuthConfig,
    *,
    code: str,
    code_verifier: str,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    if not code.strip() or not code_verifier.strip():
        raise ValueError('Canva authorization code and verifier are required.')
    return _token_request(
        config,
        {
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': config.redirect_uri,
            'code_verifier': code_verifier,
        },
        session=session,
    )


def refresh_access_token(
    config: CanvaOAuthConfig,
    *,
    refresh_token: str,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    if not refresh_token.strip():
        raise ValueError('A Canva refresh token is required.')
    return _token_request(
        config,
        {'grant_type': 'refresh_token', 'refresh_token': refresh_token},
        session=session,
    )


def access_token_is_expired(token: Mapping[str, Any], *, leeway_seconds: int = 60) -> bool:
    expires_at = float(token.get('expires_at') or 0)
    return not str(token.get('access_token') or '').strip() or expires_at <= time.time() + leeway_seconds


class CanvaConnectClient:
    '''Minimal REST client for the official Canva Connect endpoints.'''

    def __init__(
        self,
        access_token: str,
        *,
        base_url: str = CANVA_API_BASE_URL,
        session: requests.Session | None = None,
        timeout: tuple[float, float] = (5, 45),
    ) -> None:
        if not access_token.strip():
            raise ValueError('A Canva access token is required.')
        self.access_token = access_token.strip()
        self.base_url = base_url.rstrip('/')
        self.session = session or requests.Session()
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        raw_body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        request_headers = {
            'Authorization': f'Bearer {self.access_token}',
            'Accept': 'application/json',
        }
        request_headers.update(headers or {})
        try:
            response = self.session.request(
                method,
                f'{self.base_url}/{path.lstrip(chr(47))}',
                headers=request_headers,
                json=dict(json_body) if json_body is not None else None,
                data=raw_body,
                timeout=self.timeout,
            )
        except requests.RequestException as error:
            raise CanvaConnectError(
                'Canva Connect could not be reached.',
                code='CANVA_NETWORK_ERROR',
            ) from error
        request_id = str(
            response.headers.get('X-Request-Id')
            or response.headers.get('X-Request-ID')
            or ''
        )
        try:
            payload = response.json()
        except ValueError:
            payload = {'message': response.text[:1000]}
        if response.status_code >= 400:
            detail = payload.get('message') if isinstance(payload, Mapping) else ''
            raise CanvaConnectError(
                str(detail or f'Canva returned HTTP {response.status_code}.'),
                status_code=response.status_code,
                code=str(payload.get('code') or 'CANVA_API_ERROR')
                if isinstance(payload, Mapping)
                else 'CANVA_API_ERROR',
                request_id=request_id,
                payload=payload if isinstance(payload, Mapping) else {},
            )
        if not isinstance(payload, Mapping):
            raise CanvaConnectError(
                'Canva returned an invalid JSON response.',
                request_id=request_id,
            )
        return dict(payload)

    def get_brand_template_dataset(self, template_id: str) -> dict[str, Any]:
        if not template_id.strip():
            raise ValueError('A Canva Brand Template ID is required.')
        return self._request('GET', f'brand-templates/{template_id.strip()}/dataset')

    def create_autofill_job(
        self,
        *,
        brand_template_id: str | None = None,
        design_id: str | None = None,
        data: Mapping[str, Any],
        title: str = '',
    ) -> dict[str, Any]:
        if bool(brand_template_id) == bool(design_id):
            raise ValueError('Provide exactly one Canva Brand Template ID or design ID.')
        if not data:
            raise ValueError('Canva Autofill data must not be empty.')
        body: dict[str, Any] = {'data': dict(data)}
        if brand_template_id:
            body.update(
                {
                    'type': 'create_from_brand_template',
                    'brand_template_id': brand_template_id.strip(),
                }
            )
        else:
            body.update({'type': 'create_from_design', 'design_id': design_id.strip()})
        if title.strip():
            body['title'] = title.strip()[:255]
        return self._request('POST', 'autofills', json_body=body)

    def get_autofill_job(self, job_id: str) -> dict[str, Any]:
        return self._request('GET', f'autofills/{job_id.strip()}')

    def create_asset_upload_job(
        self,
        file_bytes: bytes,
        *,
        name: str,
        mime_type: str,
    ) -> dict[str, Any]:
        raw = bytes(file_bytes)
        if not raw:
            raise ValueError('The Canva asset must not be empty.')
        clean_name = Path(name).name.strip()[:50]
        if not clean_name:
            raise ValueError('A Canva asset name is required.')
        metadata = base64.b64encode(clean_name.encode('utf-8')).decode('ascii')
        return self._request(
            'POST',
            'asset-uploads',
            raw_body=raw,
            headers={
                'Content-Type': mime_type.strip().lower(),
                'Content-Length': str(len(raw)),
                'Asset-Upload-Metadata': json.dumps(
                    {'name_base64': metadata},
                    separators=(',', ':'),
                ),
            },
        )

    def get_asset_upload_job(self, job_id: str) -> dict[str, Any]:
        return self._request('GET', f'asset-uploads/{job_id.strip()}')

    def create_export_job(self, *, design_id: str, file_type: str) -> dict[str, Any]:
        clean_type = file_type.strip().lower()
        if clean_type not in {'png', 'jpg', 'pdf', 'mp4', 'gif', 'pptx'}:
            raise ValueError('Unsupported Canva export format.')
        return self._request(
            'POST',
            'exports',
            json_body={'design_id': design_id.strip(), 'format': {'type': clean_type}},
        )

    def get_export_job(self, job_id: str) -> dict[str, Any]:
        return self._request('GET', f'exports/{job_id.strip()}')

    def download_export(self, url: str, *, max_bytes: int = CANVA_MAX_DOWNLOAD_BYTES) -> bytes:
        if not url.startswith('https://'):
            raise ValueError('Canva export URLs must use HTTPS.')
        try:
            response = self.session.get(url, stream=True, timeout=self.timeout)
            response.raise_for_status()
            content_length = int(response.headers.get('Content-Length') or 0)
            if content_length > max_bytes:
                raise CanvaConnectError('The Canva export is larger than the app limit.')
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=64 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise CanvaConnectError('The Canva export is larger than the app limit.')
                chunks.append(chunk)
            return b''.join(chunks)
        except requests.RequestException as error:
            raise CanvaConnectError('The Canva export could not be downloaded.') from error


def poll_canva_job(
    fetch: Callable[[str], Mapping[str, Any]],
    job_id: str,
    *,
    attempts: int = 30,
    delay_seconds: float = 1,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    if not job_id.strip():
        raise ValueError('A Canva job ID is required.')
    if not 1 <= attempts <= 60:
        raise ValueError('Canva polling attempts must be between 1 and 60.')
    if not 0 <= delay_seconds <= 10:
        raise ValueError('Canva polling delay must be between 0 and 10 seconds.')
    last: dict[str, Any] = {}
    for index in range(attempts):
        last = dict(fetch(job_id))
        job = last.get('job') if isinstance(last.get('job'), Mapping) else last
        status = str(job.get('status') or '').strip().lower()
        if status == CANVA_JOB_SUCCESS:
            return last
        if status == CANVA_JOB_FAILURE:
            detail = job.get('error') if isinstance(job.get('error'), Mapping) else {}
            raise CanvaConnectError(
                str(detail.get('message') or 'Canva job failed.'),
                code=str(detail.get('code') or 'CANVA_JOB_FAILED'),
                payload=last,
            )
        if index < attempts - 1 and delay_seconds:
            sleep(delay_seconds)
    raise CanvaConnectError('Canva job did not finish before the polling limit.', code='CANVA_JOB_TIMEOUT', payload=last)


def extract_autofill_design(payload: Mapping[str, Any]) -> dict[str, Any]:
    job = payload.get('job') if isinstance(payload.get('job'), Mapping) else payload
    result = job.get('result') if isinstance(job.get('result'), Mapping) else {}
    design = result.get('design') if isinstance(result.get('design'), Mapping) else job.get('design')
    if not isinstance(design, Mapping) or not design.get('id'):
        raise CanvaConnectError('Canva completed without returning a design.')
    return dict(design)


def extract_export_urls(payload: Mapping[str, Any]) -> list[str]:
    job = payload.get('job') if isinstance(payload.get('job'), Mapping) else payload
    urls = job.get('urls')
    if not isinstance(urls, list) or not all(isinstance(item, str) and item.startswith('https://') for item in urls):
        raise CanvaConnectError('Canva completed without valid export URLs.')
    return list(urls)


def build_semantic_values(
    approved_post: Mapping[str, Any],
    brief: Mapping[str, Any],
    *,
    brand_kit: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    content = dict(approved_post.get('content') or {})
    details = dict(brief.get('format_details') or {})
    kit = dict(brand_kit or {})
    return {
        'date': str(content.get('Date') or ''),
        'platform': str(content.get('Platform') or ''),
        'pillar': str(content.get('Pillar') or ''),
        'format': str(content.get('Format') or brief.get('format') or ''),
        'content_idea': str(content.get('Content Idea') or ''),
        'seo_keyword_focus': str(content.get('SEO Keyword Focus') or ''),
        'cta': str(content.get('CTA') or ''),
        'caption': str(content.get('Caption') or ''),
        'reel_script': str(content.get('Reel Script') or ''),
        'headline': str(brief.get('main_headline') or ''),
        'on_visual_text': str(brief.get('on_visual_text') or ''),
        'visual_concept': str(brief.get('visual_concept') or ''),
        'visual_style': str(brief.get('visual_style') or ''),
        'asset_guidance': str(brief.get('asset_guidance') or ''),
        'brand_name': str(kit.get('brand_name') or ''),
        'website': str(kit.get('website') or ''),
        'instagram_handle': str(kit.get('instagram_handle') or ''),
        'image_direction': str(details.get('image_direction') or ''),
        'thumbnail_idea': str(details.get('thumbnail_idea') or ''),
    }


def build_autofill_data(
    dataset: Mapping[str, Any],
    semantic_values: Mapping[str, str],
    field_mapping: Mapping[str, str],
    *,
    image_asset_id: str = '',
) -> dict[str, dict[str, str]]:
    schema = dataset.get('dataset') if isinstance(dataset.get('dataset'), Mapping) else dataset
    if not isinstance(schema, Mapping) or not schema:
        raise ValueError('The Canva template has no Autofill fields.')
    result: dict[str, dict[str, str]] = {}
    for semantic, canva_field in field_mapping.items():
        clean_semantic = str(semantic).strip()
        clean_field = str(canva_field).strip()
        if not clean_semantic or not clean_field:
            continue
        if clean_field not in schema:
            raise ValueError(f'Canva template field {clean_field} is not in its dataset.')
        definition = schema[clean_field]
        field_type = str(definition.get('type') if isinstance(definition, Mapping) else definition).strip().lower()
        if field_type == 'image':
            if not image_asset_id:
                continue
            result[clean_field] = {'type': 'image', 'asset_id': image_asset_id}
        elif field_type == 'text':
            value = str(semantic_values.get(clean_semantic) or '').strip()
            if value:
                result[clean_field] = {'type': 'text', 'text': value[:4000]}
        else:
            raise ValueError(
                f'Canva field {clean_field} uses unsupported Autofill type {field_type}. '
                'Map only text and image fields for this workflow.'
            )
    if not result:
        raise ValueError('The Canva mapping produced no usable Autofill values.')
    return result


def export_format_for_design(design_format: str) -> tuple[str, str, str]:
    clean = str(design_format or '').strip().casefold()
    if clean == 'carousel':
        return 'pdf', 'application/pdf', '.pdf'
    if clean in {'reel', 'video'}:
        return 'mp4', 'video/mp4', '.mp4'
    return 'png', 'image/png', '.png'


def default_field_mapping(dataset: Mapping[str, Any]) -> dict[str, str]:
    schema = dataset.get('dataset') if isinstance(dataset.get('dataset'), Mapping) else dataset
    if not isinstance(schema, Mapping):
        return {}
    preferred = {
        'headline': ('HEADLINE', 'TITLE', 'MAIN_HEADLINE'),
        'on_visual_text': ('ON_VISUAL_TEXT', 'TEXT', 'OVERLAY_TEXT'),
        'caption': ('CAPTION', 'BODY', 'COPY'),
        'cta': ('CTA', 'CALL_TO_ACTION'),
        'visual_concept': ('VISUAL_CONCEPT', 'CONCEPT'),
        'brand_name': ('BRAND_NAME', 'BRAND'),
    }
    result: dict[str, str] = {}
    names = {str(name).upper(): str(name) for name in schema}
    for semantic, options in preferred.items():
        for option in options:
            if option in names:
                result[semantic] = names[option]
                break
    return result
