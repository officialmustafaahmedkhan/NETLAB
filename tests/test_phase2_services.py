from app.workspace import Workspace

def test_host_dhcp_dns_http_service_state_persists():
    w=Workspace()
    sw=w.net.add_switch('SW1')
    srv=w.net.add_host('SRV1')
    pc=w.net.add_host('PC1')
    srv.primary.enabled=True
    srv.primary.set_ip('10.0.0.10','255.255.255.0')
    pc.primary.enabled=True
    w.net.connect('PC1','eth0','SW1','FastEthernet0/0')
    w.net.connect('SRV1','eth0','SW1','FastEthernet0/1')
    srv.services['dhcp']['enabled']=True
    srv.services['dhcp']['pools']=[{'name':'LAN','network':'10.0.0.0','mask':'255.255.255.0','gateway':'10.0.0.1','dns':'10.0.0.10'}]
    srv.services['dns']['enabled']=True
    srv.services['dns']['records']=[{'name':'www.lab.local','ip':'10.0.0.10'}]
    srv.services['http']['enabled']=True
    srv.services['http']['pages']=[{'path':'/','content':'<h1>Hello NetLab</h1>'}]

    assert w.net.resolve_name('www.lab.local') == '10.0.0.10'
    lease = w.net.dhcp_request('PC1')
    assert lease and lease['ip'].startswith('10.0.0.')
    assert pc.gateway == '10.0.0.1'
    assert pc.dns_server == '10.0.0.10'

    snap=w.snapshot()
    w2=Workspace(); w2.restore(snap)
    srv2=w2.net.devices['SRV1']
    assert srv2.services['http']['enabled'] is True
    assert srv2.services['dns']['records'][0]['name'] == 'www.lab.local'
