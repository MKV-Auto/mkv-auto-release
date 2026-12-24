import { sortTitlesForDisplay } from './title-display-sort.util';

describe('sortTitlesForDisplay', () => {
  it('keeps titles with same segment_map adjacent (cluster)', () => {
    const a = {
      title_id: 'a',
      type: 'MainMovie',
      segment_map: '1,2',
      duration: 100,
      size: 1000,
      order_index: 0,
    };
    const b = {
      title_id: 'b',
      type: 'MainMovie',
      segment_map: '1,2',
      duration: 200,
      size: 2000,
      order_index: 1,
    };
    const c = {
      title_id: 'c',
      type: 'MainMovie',
      segment_map: '9',
      duration: 150,
      size: 1500,
      order_index: 2,
    };
    const ordered = sortTitlesForDisplay([c, a, b]);
    const ids = ordered.map((t) => t.title_id);
    expect(ids.indexOf('a')).toBeLessThan(ids.indexOf('c'));
    expect(ids.indexOf('b')).toBeLessThan(ids.indexOf('c'));
    expect(Math.abs(ids.indexOf('a') - ids.indexOf('b'))).toBe(1);
  });

  it('lists the angles of one playlist in angle order (#904)', () => {
    const angle = (n: number, size: number) => ({
      title_id: `a${n}`, source_file: '00850.mpls', angle: n, duration: 7484, size, type: 'ignore',
      segment_map: `${300 + n},301`,
    });
    const sorted = sortTitlesForDisplay([angle(3, 900), angle(1, 500), angle(2, 700)]);
    expect(sorted.map((t: any) => t.angle)).toEqual([1, 2, 3]);
  });
});
