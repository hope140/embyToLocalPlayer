class EmbyApiThin:
    def __init__(self, data=None, *, host='', api_key='', user_id=''):
        from utils.net_tools import requests_urllib

        self.req = requests_urllib
        if not data and not all([host, api_key, user_id]):
            raise ValueError('EmbyApiThin: data or host api_key required')
        self.host = host.rstrip('/').split('/web/index')[0]
        self.api_key = api_key
        self.user_id = user_id
        if data:
            self.host = f"{data['scheme']}://{data['netloc']}"
            self.api_key = data['api_key']
            self.user_id = data.get('user_id', '')
        self.headers = {
            'User-Agent': 'embyToLocalPlayer/1.1',
            'Referer': f'{self.host}/web/index.html',
            'X-Emby-Authorization': f'MediaBrowser Client="embyToLocalPlayer",Token="{self.api_key}"',
            'Authorization': f'MediaBrowser Client="embyToLocalPlayer",Token="{self.api_key}"',
        }

    def get(self, path, params=None, get_json=True, timeout=5):
        params = dict(params or {})
        params.update(
            {
                'X-Emby-Token': self.api_key,
                'Authorization': f'MediaBrowser Client="embyToLocalPlayer",Token="{self.api_key}"',
            }
        )
        url = rf'{self.host}/emby/{path}'
        return self.req(url, params=params, get_json=get_json, headers=self.headers, timeout=timeout)

    def get_playback_info(self, item_id, timeout=15):
        params = {'IsPlayback': 'false'}
        if self.user_id:
            params['UserId'] = self.user_id
        return self.get(f'Items/{item_id}/PlaybackInfo', params=params, timeout=timeout)
