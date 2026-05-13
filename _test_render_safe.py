import py_compile, unicodedata
py_compile.compile('make_journal_infographic.py', doraise=True)
print('syntax OK')

# Inline only the helpers we need
exec(open('make_journal_infographic.py').read().split('def pick_journal')[0])

tests = [
    ('Пэйдэ Лю',            'Peyde Lyu'),
    ('Luis Mart\u0131\u0301nez', 'Luis Martinez'),
    ('Ba\u015far \u00d6ztay\u015fi', 'Basar Oztaysi'),
    ('Jess Alcal\u2010Fdez', 'Jess Alcal-Fdez'),
    ('Normal Name',          'Normal Name'),
]
all_ok = True
for inp, expected in tests:
    got = render_safe(inp)
    ok = got == expected
    if not ok:
        all_ok = False
    print(f'  {inp!r:38s} -> {got!r:28s} {"OK" if ok else "FAIL expected " + repr(expected)}')
print('ALL OK' if all_ok else 'SOME FAILED')

