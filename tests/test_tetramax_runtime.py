"""License-free tests for native request validation, shared capacity and cleanup."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tetramax_backend as backend
import tetramax_seats as seats
from tetramax_service import JobPool

DESIGN = 'module design(input a, input b, output y, output z); wire n; AND2 U1(.Y(n),.A(a),.B(b)); BUF U2(.Y(y),.A(n)); INV U3(.Y(z),.A(n)); endmodule'
CELLS = 'module AND2(input A, input B, output Y); and g(Y,A,B); endmodule\nmodule INV(input A, output Y); not g(Y,A); endmodule\nmodule BUF(input A, output Y); buf g(Y,A); endmodule\n'

@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setenv('TMAX_LOCK_DIR', str(tmp_path))
    monkeypatch.setenv('TMAX_MAX_CONCURRENT', '2')
    monkeypatch.delenv('TMAX_SERVER_FILE', raising=False)
    monkeypatch.delenv('TMAX_SERVER_URL', raising=False)
    return tmp_path


def test_metadata_and_vectors():
    model = backend.SimulationNetlist('module real_top (a,y) ; input [2:0] a; output y; endmodule')
    assert model.top == 'real_top'
    assert model.input_nets == ['a[0]', 'a[1]', 'a[2]']
    assert backend.assignment('a[2]:1,a[0]:0,a[1]:1', model.input_nets) == {'a[0]':0,'a[1]':1,'a[2]':1}
    for bad in ('a:1,a:0', "{'a':1,'a':0}", {'a':True}, {'a':'x'}, {'a':0,'extra':1}):
        with pytest.raises(ValueError):
            backend.assignment(bad, ['a'])
    with pytest.raises(ValueError):
        backend.make_request(DESIGN, {'a':1,'b':1}, {'y':1,'z':0}, 'sa0 missing')
    # Don't-cares: accepted only when asked for, kept as 'x', still exact net sets.
    assert backend.assignment({'a':'X','b':1}, ['a','b'], allow_x=True) == {'a':'x','b':1}
    assert backend.assignment('b: x, a: 0', ['a','b'], allow_x=True) == {'a':0,'b':'x'}
    for bad in ({'a':'x'}, {'a':'y','b':1}, {'a':'x'}):
        with pytest.raises(ValueError):
            backend.assignment(bad, ['a','b'], allow_x=bad == {'a':'y','b':1})
    request = backend.make_request(DESIGN, {'a':'x','b':1}, {'y':'x','z':0}, 'sa0 n')
    assert request['input_vector'] == {'a':'x','b':1}
    first = backend.make_request(DESIGN, {'a':1,'b':1}, {'y':1,'z':0}, 'sa0 n')
    second = backend.make_request(DESIGN, {'a':1,'b':1}, {'y':0,'z':1}, 'sa0 n')
    assert first == second  # Model output claims never determine simulation.


def test_stil_preserves_single_literal_backslash_in_port_names(tmp_path):
    from tetramax_stil import write_vector_stil
    path = tmp_path/'vector.stil'
    write_vector_stil(path, [r'\1_pad'], {r'\1_pad':1}, [r'\24_pad'])
    text = path.read_text()
    assert r'"\1_pad" In;' in text
    assert r'"\24_pad" Out;' in text
    assert r'"\\1_pad"' not in text
    assert "\"_pi\" = '" + r'"\1_pad"' + "';" in text


def test_stil_signal_groups_stay_under_the_reader_line_limit(tmp_path):
    # TetraMAX O-2018 rejects a line over 50,000 characters (M18). The widest
    # v5 netlist has 4,181 inputs, and its group on one line was 81,953.
    from tetramax_stil import write_vector_stil
    inputs = [f'cfg_vf_tph_st_mode[{i}]' for i in range(4200)]
    outputs = [f'cfg_mgmt_addr[{i}]' for i in range(400)]
    path = tmp_path/'vector.stil'
    write_vector_stil(path, inputs, {n: i % 2 for i, n in enumerate(inputs)}, outputs)
    text = path.read_text()
    assert max(map(len, text.splitlines())) < 50000
    # Only the line breaks changed: the group expressions name the same
    # signals in the same order.
    flat = ' '.join(text.split())
    for group, names in [('_pi', inputs), ('_po', outputs)]:
        assert f'"{group}" = \'' + ' + '.join(f'"{n}"' for n in names) + "';" in flat


def test_stil_marks_dont_care_inputs_unknown(tmp_path):
    from tetramax_stil import pi_bit_string, write_vector_stil
    assert pi_bit_string(['a','b','c'], {'a':1,'b':'x','c':0}) == '1N0'
    with pytest.raises(ValueError):
        pi_bit_string(['a'], {'a':'z'})
    path = tmp_path/'vector.stil'
    write_vector_stil(path, ['a','b'], {'a':'x','b':1}, ['y'])
    assert '"_pi"=N1;' in path.read_text()


def test_string_vectors_keep_dont_cares():
    import fault_sim
    assert fault_sim.convert_string_to_dict('a: 1, b: x,c:X') == {'a':1,'b':'x','c':'x'}


def test_escaped_literal_is_distinct_from_bus_bit():
    design = (Path(__file__).parent/'fixtures/tetramax_neuron_ram.v').read_text()
    model = backend.SimulationNetlist(design)
    literal = r'\weights_out[15]'
    bit = 'weights_out[15]'
    assert literal in model.all_nets and bit in model.output_nets
    assert model.native_names[literal] != model.native_names[bit]
    assert model.native_names[bit] == bit
    assert model.netlist == design
    assert f'assign {bit} = {model.native_names[literal]} ;' in model.native_netlist
    inputs = dict.fromkeys(model.input_nets, 0)
    outputs = dict.fromkeys(model.output_nets, 0)
    for target in (literal, bit):
        assert backend.make_request(design, inputs, outputs, 'sa1 '+target)['fault_net'] == target


def test_private_net_names_avoid_existing_names_and_preserve_comments():
    design = 'module d(input a, output [0:0] y); wire \\y[0] ; assign \\y[0] = a; assign y[0] = \\y[0] ; endmodule'
    first = backend.SimulationNetlist(design)
    reserved = first.native_names[r'\y[0]']
    design = design.replace('endmodule', f'wire {reserved}; // \\y[0] stays in this comment\nendmodule')
    model = backend.SimulationNetlist(design)
    assert model.native_names[r'\y[0]'] != reserved
    assert '// \\y[0] stays in this comment' in model.native_netlist
    assert len(set(map(backend.canonical, model.native_names.values()))) == len(model.all_nets)


def test_scalar_alias_groups_exclude_logic_constants_and_distinct_escaped_nets():
    design = r'''module d(input [1:0] a, output y);
wire first, last, inverted, tied, \a[0] ;
assign last = first;
assign first = a[0];
assign inverted = ~a[0];
assign tied = 1'b0;
// assign inverted = first;
/* assign tied = first; */
BUF U0(.A(last),.Y(y));
BUF U1(.A(a[1]),.Y(\a[0] ));
endmodule'''
    model = backend.SimulationNetlist(design)
    assert len(model.net_aliases) == 1
    assert set(model.net_aliases[0]) == {'first', 'last', 'a[0]'}
    assert model.native_names[r'\a[0]'] != model.native_names['a[0]']


def test_strict_selection_without_binary(monkeypatch):
    import fault_sim
    monkeypatch.setenv('FAULT_SIM_BACKEND','tetramax')
    monkeypatch.setenv('TMAX_BIN','/missing/tmax')
    assert fault_sim.resolve_fault_sim_runner().__name__ == 'tetramax_fault_sim'
    assert isinstance(fault_sim.prepare_netlist(DESIGN), backend.SimulationNetlist)
    with pytest.raises(seats.SimulationError):
        backend.configuration()
    monkeypatch.setenv('FAULT_SIM_BACKEND','typo')
    with pytest.raises(ValueError):
        fault_sim.resolve_fault_sim_runner()


def test_version_preflight_without_display(tmp_path, monkeypatch):
    monkeypatch.delenv('DISPLAY', raising=False)
    binary = tmp_path / 'tmax'
    binary.write_text(f'#!{sys.executable}\n' + '''
import os
import sys
if '-shell' not in sys.argv and not os.environ.get('DISPLAY'):
    sys.exit('ERROR: DISPLAY variable was not set')
if '-version' not in sys.argv:
    sys.exit('Expected a version-only probe')
print('TetraMAX O-2018.06-SP1')
''')
    binary.chmod(0o755)
    fingerprint, version = backend._identity({}, str(binary), [])
    assert version == 'TetraMAX O-2018.06-SP1'
    assert len(fingerprint) == 64


@pytest.mark.parametrize('status', ['NO', 'INVALID'])
def test_recorded_not_observed_result(pool, monkeypatch, status):
    # Replay the actual demux_1_to_4 simulation that aborted the initial eval.
    # No simulator executable or license is used by this regression test.
    fixture = json.loads((Path(__file__).parent / 'fixtures/tetramax_not_observed.json').read_text())
    recorded_id = dict(line.split('\t') for line in fixture['result.tsv'].splitlines())['complete']
    monkeypatch.setattr(backend.uuid, 'uuid4', lambda: SimpleNamespace(hex=recorded_id))
    request = backend.make_request(fixture['design.v'], {'din':0, 's0':0, 's1':1},
                                   {'a':0, 'b':0, 'c':0, 'd':0}, 'sa0 s1')
    model = backend.SimulationNetlist(request['netlist'])

    def replay(command, *, env, cwd, cancel):
        for name, content in fixture.items():
            if name == 'result.tsv':
                content = content.replace('fault_status\tNO', 'fault_status\t' + status)
            (Path(cwd) / name).write_text(content)
        (Path(cwd) / 'licenses.log').write_text('test fixture\n')
        return subprocess.CompletedProcess(command, 0, stdout='', stderr='')

    monkeypatch.setattr(backend, 'run_tmax_subprocess', replay)
    if status == 'INVALID':
        with pytest.raises(seats.SimulationError, match='Unsupported native fault status'):
            backend._run(request, model, 'test-tmax', [], 'O-2018.06-SP1', 'test-key', None)
        return
    result = backend._run(request, model, 'test-tmax', [], 'O-2018.06-SP1', 'test-key', None)
    assert result['status'] == 'ok'
    assert result['fault_status'] == 'NO'
    assert result['detected'] is False
    assert result['indeterminate'] is False
    assert result['values']['s1'] == [1, 0]  # Activated, but blocked at the outputs.
    assert all(result['values'][po] == [0, 0] for po in result['outputs'])


def test_pool_limit_disabled_conflict_and_drain(pool, monkeypatch):
    with seats.acquire_tmax_seat(0):
        with seats.acquire_tmax_seat(0):
            with pytest.raises(seats.SimulationError, match='Timed out'):
                with seats.acquire_tmax_seat(0):
                    pytest.fail('Third worker acquired')
    monkeypatch.setenv('TMAX_MAX_CONCURRENT','3')
    with pytest.raises(seats.SimulationError, match='belongs'):
        with seats.acquire_tmax_seat(0):
            pass
    monkeypatch.setenv('TMAX_MAX_CONCURRENT','0')
    with pytest.raises(seats.SimulationError, match='disabled'):
        with seats.acquire_tmax_seat(0):
            pass
    monkeypatch.setenv('TMAX_MAX_CONCURRENT','2')
    (pool/'DRAIN').touch()
    with pytest.raises(seats.SimulationError, match='draining'):
        with seats.acquire_tmax_seat(0):
            pass


def test_tcl_error_survives_service_exception(pool, monkeypatch):
    request = backend.make_request(DESIGN, {'a':1,'b':1}, {'y':0,'z':0}, 'sa0 n')
    def fail(command, *, env, cwd, cancel):
        (Path(cwd)/'error.txt').write_text('No unique native driver for requested net fault n\n')
        raise subprocess.CalledProcessError(1, command, output='simulator output', stderr='simulator error')
    monkeypatch.setattr(backend, 'run_tmax_subprocess', fail)
    with pytest.raises(seats.SimulationError, match='No unique native driver for requested net fault n') as caught:
        backend._run(request, backend.SimulationNetlist(DESIGN), 'test-tmax', [], 'test-version', 'test-key', None)
    assert 'diagnostics:' in str(caught.value)
    assert next((pool/'runs').glob('request_*/stderr.log')).read_text() == 'simulator error'


def test_empty_tcl_error_preserves_native_stdout_diagnostic(pool, monkeypatch):
    request = backend.make_request(DESIGN, {'a':1,'b':1}, {'y':0,'z':0}, 'sa0 n')
    diagnostic = 'Error: unresolved reference (Signal "1_pad" was not found in netlist). (V5-1)'
    def fail(command, *, env, cwd, cancel):
        (Path(cwd)/'error.txt').write_text('\n')
        raise subprocess.CalledProcessError(1, command, output='build log\n'+diagnostic,
                                            stderr='TMAX_REQUEST_ERROR: \n')
    monkeypatch.setattr(backend, 'run_tmax_subprocess', fail)
    with pytest.raises(seats.SimulationError) as caught:
        backend._run(request, backend.SimulationNetlist(DESIGN), 'test-tmax', [], 'test-version', 'test-key', None)
    assert diagnostic in str(caught.value)
    assert 'diagnostics:' in str(caught.value)


def test_supervised_exit_timeout_cancel(pool):
    def run(code, **kwargs):
        return seats.run_tmax_subprocess([sys.executable,'-c',code], env=os.environ.copy(),cwd=str(pool),**kwargs)
    assert run("print('complete')").stdout.strip() == 'complete'
    with pytest.raises(seats.SimulationError, match='exceeded'):
        run('import time; time.sleep(60)', timeout_s=0.2)
    event = threading.Event()
    timer = threading.Timer(0.3,event.set)
    timer.start()
    with pytest.raises(seats.SimulationCancelled):
        run('import time; time.sleep(60)', cancel=event)
    timer.join()
    assert all(json.loads(p.read_text())['state']=='IDLE' for p in pool.glob('seat_*.json'))
    assert not list(pool.glob('*.quarantined'))


def test_owner_death_cleans_descendants(pool, monkeypatch):
    monkeypatch.setenv('TMAX_MAX_CONCURRENT','1')
    pidfile=pool/'descendant.pid'
    child = "import os,time; from pathlib import Path; Path('descendant.pid').write_text(str(os.getpid())); time.sleep(60)"
    wrapper = 'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c",'+repr(child)+']); time.sleep(60)'
    code = 'from tetramax_seats import run_tmax_subprocess; import os,sys; run_tmax_subprocess([sys.executable,"-c",'+repr(wrapper)+'],env=os.environ.copy(),cwd='+repr(str(pool))+')'
    env=dict(os.environ, PYTHONPATH=str(Path(backend.__file__).parent))
    owner=subprocess.Popen([sys.executable,'-c',code],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        deadline=time.monotonic()+5
        while not pidfile.exists() and time.monotonic()<deadline:
            time.sleep(0.05)
        assert pidfile.exists()
        descendant=int(pidfile.read_text())
        owner.kill()
        owner.wait()
        with seats.acquire_tmax_seat(8):
            assert not Path(f'/proc/{descendant}').exists()
        assert json.loads((pool/'seat_0.json').read_text())['owner_lost'] is True
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.wait()


def test_uncertified_slot_is_quarantined(pool):
    (pool/'seat_0.json').write_text('{"state":"RUNNING"}')
    with seats.acquire_tmax_seat(0) as (_,state):
        assert state.name == 'seat_1'
    assert (pool/'seat_0.quarantined').exists()


def test_cache_coalesces_and_caches_negative(pool, monkeypatch):
    count=[]
    monkeypatch.setattr(backend,'configuration',lambda:('mock',[]))
    monkeypatch.setattr(backend,'_identity',lambda *a:('identity','test-version'))
    def run(*args):
        count.append(1)
        time.sleep(0.1)
        return {'schema':backend.VERSION,'identity':'identity','detected':False,'cache_hit':False}
    monkeypatch.setattr(backend,'_run',run)
    req=backend.make_request(DESIGN,{'a':0,'b':0},{'y':0,'z':0},'sa0 n')
    with ThreadPoolExecutor(8) as executor:
        results=list(executor.map(lambda _:backend.simulate(req),range(8)))
    assert len(count)==1
    assert all(r['detected'] is False for r in results)
    assert sum(r['cache_hit'] for r in results)==7
    assert not backend._key_locks


def test_service_bounded_cancel_idempotency():
    active=[]
    started=threading.Event()
    def runner(payload,cancel):
        active.append(payload)
        started.set()
        if not cancel.wait(2):
            raise AssertionError('Cancellation did not reach worker')
        raise seats.SimulationCancelled('cancelled')
    service=JobPool(1,1,runner)
    try:
        service.submit('a'*32,{'i':1})
        assert started.wait(2)
        service.submit('a'*32,{'i':1})
        service.submit('b'*32,{'i':2})
        with pytest.raises(seats.SimulationError,match='full'):
            service.submit('c'*32,{})
        with pytest.raises(ValueError,match='reused'):
            service.submit('a'*32,{'i':2})
        service.cancel('a'*32)
        service.cancel('b'*32)
    finally:
        service.close()
    assert service.poll('a'*32)['error_type']=='infrastructure'


def test_service_handles_two_rank_reward_bursts(monkeypatch):
    """Exercise the HTTP boundary, not just the simulator worker queue."""
    from tetramax_service import TetraMaxHTTPServer, handler, remote_simulate
    service = JobPool(16, 128, lambda payload, cancel: payload)
    server = TetraMaxHTTPServer(('127.0.0.1', 0), handler(service, 'test-token'))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.delenv('TMAX_SERVER_FILE', raising=False)
    monkeypatch.setenv('TMAX_SERVER_URL', f'http://127.0.0.1:{server.server_port}')
    monkeypatch.setenv('TMAX_SERVER_TOKEN', 'test-token')
    barrier = threading.Barrier(32)

    def client(index):
        barrier.wait(timeout=30)
        return remote_simulate({'index': index})

    try:
        # Two ranks with sixteen reward workers each, repeated for a full
        # candidate batch. A five-connection backlog loses these bursts.
        with ThreadPoolExecutor(32) as executor:
            results = list(executor.map(client, range(256)))
        assert results == [{'index': i} for i in range(256)]
    finally:
        server.shutdown()
        server.server_close()
        service.close()
        thread.join(timeout=5)


def test_reconfiguration_requires_proven_cleanup(pool):
    from tetramax_pool import reconfigure
    with pytest.raises(seats.SimulationError,match='Drain'):
        reconfigure(pool)
    with seats.acquire_tmax_seat(0):
        (pool/'DRAIN').touch()
        with pytest.raises(BlockingIOError):
            reconfigure(pool)
    (pool/'seat_0.json').write_text('{"state":"RUNNING"}')
    with pytest.raises(seats.SimulationError,match='unconfirmed'):
        reconfigure(pool)
    (pool/'seat_0.json').write_text('{"state":"IDLE"}')
    (pool/'seat_0.quarantined').touch()
    with pytest.raises(seats.SimulationError,match='Quarantined'):
        reconfigure(pool)
    (pool/'seat_0.quarantined').unlink()
    reconfigure(pool)
    assert json.loads((pool/'pool.json').read_text())['seats']==2
    assert (pool/'DRAIN').exists()
