#!/usr/bin/env python3
import re
import logging
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)


class EVENGApiClient:
    """REST API client for EVE-NG — resolves live node Telnet port assignments."""

    def __init__(self, host, port=443, use_ssl=True):
        scheme = 'https' if use_ssl else 'http'
        # Omit port from URL when it matches the scheme default to avoid
        # confusing some nginx proxies that check the Host header.
        default_port = 443 if use_ssl else 80
        netloc = host if port == default_port else f"{host}:{port}"
        self.base_url = f"{scheme}://{netloc}/api"
        self.session = requests.Session()
        self.session.verify = False
        # Disable automatic redirect-following for POST requests: EVE-NG nginx
        # redirects HTTP→HTTPS, which causes requests to downgrade POST to GET
        # and receive a 404.  We handle redirects manually in login().
        self.session.max_redirects = 0

    def login(self, username, password):
        resp = self.session.post(
            f"{self.base_url}/auth/login",
            json={"username": username, "password": password, "html5": "-1"},
            timeout=10,
            allow_redirects=False,
        )
        # Follow a redirect only if it is to the same endpoint over HTTPS.
        if resp.is_redirect:
            location = resp.headers.get('Location', '')
            logger.info(f"EVE-NG API: following redirect to {location}")
            resp = self.session.post(
                location,
                json={"username": username, "password": password, "html5": "-1"},
                timeout=10,
                allow_redirects=False,
            )
        resp.raise_for_status()
        logger.info("EVE-NG API: authenticated successfully")
        return resp.json()

    def logout(self):
        try:
            self.session.get(f"{self.base_url}/auth/logout", timeout=5)
            logger.info("EVE-NG API: session closed")
        except Exception:
            pass

    def list_templates(self):
        """Return {template_id: display_name} for all templates known to this EVE-NG server.

        Endpoint: GET /api/list/templates/
        Example entry: {"iol": "Cisco IOL", "vmx": "Juniper vMX", ...}
        The display name is the only vendor-adjacent field the API exposes.
        """
        resp = self.session.get(f"{self.base_url}/list/templates/", timeout=10)
        resp.raise_for_status()
        return resp.json().get('data', {})

    def list_folders(self, folder='/'):
        """Return the raw API response for a folder listing.

        Use folder='/' to list the root, or pass a username to list their labs.
        Returns the full parsed JSON so callers can inspect the structure.
        """
        resp = self.session.get(
            f"{self.base_url}/folders{folder}",
            timeout=10
        )
        resp.raise_for_status()
        return resp.json()

    def get_lab_nodes(self, lab_path):
        """Return {node_name: telnet_port} for all nodes in the given lab.

        lab_path: e.g. 'admin/mylab.unl' or '/User1/Lab1.unl' (leading slash optional).
        Only nodes whose console URL is a telnet:// URL are included.
        """
        path = lab_path.lstrip('/')
        resp = self.session.get(
            f"{self.base_url}/labs/{path}/nodes",
            timeout=10
        )
        resp.raise_for_status()
        data = resp.json().get('data', {})

        port_map = {}
        for node in data.values():
            name = node.get('name', '')
            url = node.get('url', '')
            port = self._extract_telnet_port(url)
            if name and port:
                port_map[name] = port
            elif name:
                logger.warning(
                    f"EVE-NG API: no telnet port in URL for node '{name}' (url='{url}')"
                )

        logger.info(f"EVE-NG API: resolved {len(port_map)} node(s) from lab '{lab_path}'")
        return port_map

    def get_lab_links(self, lab_path, node_id_to_name=None):
        """Return physical cable connections as drawn in the EVE-NG topology editor.

        lab_path: e.g. 'admin/mylab.unl' (leading slash optional).
        node_id_to_name: optional {node_id: name} dict to resolve IDs to labels.
            If omitted the raw integer node IDs are used as endpoint keys.

        Returns a list of dicts:
            [{'src_name': 'SW1', 'src_if': 'e0/0',
              'dst_name': 'SW2', 'dst_if': 'e0/1'}, ...]

        Returns [] when the endpoint is not available (older EVE-NG builds).
        """
        path = lab_path.lstrip('/')
        resp = self.session.get(
            '{}/labs/{}/links'.format(self.base_url, path),
            timeout=10
        )
        if not resp.ok:
            logger.warning(
                'EVE-NG API: /labs/{}/links returned {} — '
                'topology from API unavailable'.format(path, resp.status_code)
            )
            return []

        body = resp.json()
        data = body.get('data', {})

        # Log the raw structure on first call so callers can see the actual shape
        # (different EVE-NG versions return different schemas for this endpoint).
        logger.info('EVE-NG API links raw response: {}'.format(
            str(body)[:400]))

        id_map = node_id_to_name or {}
        links  = []

        # data may be a dict {link_id: link_obj} or a list [link_obj, ...]
        items = list(data.values()) if isinstance(data, dict) else (
                data if isinstance(data, list) else [])

        for link in items:
            if isinstance(link, dict):
                src_id = str(link.get('source', link.get('src', '')))
                dst_id = str(link.get('destination', link.get('dst', '')))
                src_if = link.get('source_label',
                         link.get('src_label',
                         link.get('source_if', '')))
                dst_if = link.get('destination_label',
                         link.get('dst_label',
                         link.get('destination_if', '')))
                if src_id and dst_id:
                    links.append({
                        'src_name': id_map.get(src_id, src_id),
                        'src_if':   src_if,
                        'dst_name': id_map.get(dst_id, dst_id),
                        'dst_if':   dst_if,
                    })
            else:
                # Unexpected format — log so we can adapt the parser next run
                logger.warning(
                    'EVE-NG API links: unrecognised link entry type {}: {}'.format(
                        type(link).__name__, str(link)[:120]))

        logger.info(
            'EVE-NG API: {} link(s) parsed from lab \'{}\''.format(len(links), lab_path)
        )
        return links

    @staticmethod
    def _extract_telnet_port(url):
        """Parse the port number from a 'telnet://host:port' URL string."""
        match = re.search(r'telnet://[^:]+:(\d+)', url)
        return int(match.group(1)) if match else None
