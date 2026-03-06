import os
import requests.utils

def test_should_bypass_proxies():
    # Set up environment variables for the test
    original_no_proxy = os.environ.get('no_proxy')
    os.environ['no_proxy'] = '192.168.0.0/24,127.0.0.1,localhost.localdomain,172.16.1.1,google.com:6000'

    try:
        # Test with an IP that should bypass the proxy
        url = 'http://192.168.0.1/'
        assert requests.utils.should_bypass_proxies(url, None) == True

        # Test with an IP that should not bypass the proxy
        url = 'http://192.168.1.1/'
        assert requests.utils.should_bypass_proxies(url, None) == False

        # Test with a hostname and port that should bypass the proxy
        url = 'http://google.com:6000/'
        assert requests.utils.should_bypass_proxies(url, None) == True

        # Test with a hostname that should not bypass the proxy
        url = 'http://example.com/'
        assert requests.utils.should_bypass_proxies(url, None) == False
    finally:
        # Restore the original environment variable
        if original_no_proxy is None:
            del os.environ['no_proxy']
        else:
            os.environ['no_proxy'] = original_no_proxy
