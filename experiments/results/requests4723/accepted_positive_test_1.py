import os
from requests.utils import should_bypass_proxies

def test_should_bypass_proxies():
    # Set up the environment variable for no_proxy
    original_no_proxy = os.environ.get('no_proxy')
    os.environ['no_proxy'] = '192.168.0.0/24,127.0.0.1,localhost.localdomain,172.16.1.1,google.com:6000'

    try:
        # Test cases
        assert should_bypass_proxies('http://192.168.0.1/', None) == True, "Should bypass for IP in CIDR"
        assert should_bypass_proxies('http://172.16.1.12/', None) == False, "Should not bypass for IP not in no_proxy"
        assert should_bypass_proxies('http://google.com:6000/', None) == True, "Should bypass for domain with port in no_proxy"
    finally:
        # Restore the original environment variable
        if original_no_proxy is None:
            del os.environ['no_proxy']
        else:
            os.environ['no_proxy'] = original_no_proxy
