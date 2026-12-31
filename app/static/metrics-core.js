// Interpolate adjacent measurements, retaining each original position and gap.
// Limiting the tangent to the smaller adjacent slope prevents false extrema.
window.fvMetricPath = points => {
  const slope = (a,b) => !a || !b || b[2] || b[0] <= a[0] ? null : (b[1]-a[1])/(b[0]-a[0]);
  const tangent = (m,n) => n == null ? m : m*n <= 0 ? 0 : Math.sign(m)*Math.min(Math.abs(m),Math.abs(n));
  const xy = (x,y) => x.toFixed(2) + ' ' + y.toFixed(2);
  let d = '';
  for (let i=0; i<points.length; i++) {
    const a=points[i-1], b=points[i], [x,y,move]=b;
    if (!a || move) {
      d += 'M' + xy(x,y);
      continue;
    }
    const m=slope(a,b), before=slope(points[i-2],a), after=slope(b,points[i+1]);
    if (m == null || m === 0 || (before == null && after == null)) {
      d += 'L' + xy(x,y);
      continue;
    }
    const dx = (x-a[0])*.23;
    d += 'C' + xy(a[0]+dx,a[1]+dx*tangent(m,before)) + ' ' +
      xy(x-dx,y-dx*tangent(m,after)) + ' ' + xy(x,y);
  }
  return d;
};

// A 0.1 percentage point change should not fill a whole miniature chart.
window.fvPercentRange = (min,max) => {
  const span = Math.max(5,max-min);
  const low = Math.max(0,Math.min(100-span,(min+max-span)/2));
  return [low,low+span];
};

// The HTML seed is rounded to a second and predates download and script startup.
// Re-anchor to the API's response clock, never to the sample being validated.
window.fvServerClock = start => {
  const ticks = () => performance.now();
  let origin = start - ticks();
  let pending = null, lastStamp = null;
  const now = () => origin + ticks();
  const sync = stamp => {
    const server = typeof stamp === 'string' ? Date.parse(stamp) : NaN;
    if (!Number.isFinite(server) || server === lastStamp) return;
    lastStamp = server;
    const tick = ticks(), delta = server - (origin + tick);
    if (delta <= 120000) {
      if (delta > 0) origin += delta;
      if (delta >= -1000) pending = null;
      return;
    }
    // performance.now() can pause while the device sleeps. Confirm a large
    // jump across polls, not with a replay or two concurrent API calls.
    if (pending && server < pending.server) {
      // Do not turn A, an older B and a replay of A into two fresh samples.
      pending = null;
    } else if (!pending || Math.abs(delta - pending.delta) > 1000) {
      pending = {server, tick, delta};
    } else if (tick - pending.tick >= 1000 && server - pending.server >= 1000) {
      origin += delta;
      pending = null;
    }
  };
  return {now, sync};
};

// Reduce only the drawing. Keep the complete timeline for the cursor and scale.
// Each continuous section retains its endpoints, maximum, minimum and one
// representative sample per horizontal bucket, chosen by triangle area.
window.fvThinLine = (line, step) => {
  const result = [];
  for (let begin=0, end; begin<line.length; begin=end) {
    end = begin+1;
    let low=begin, high=begin;
    while (end<line.length && !line[end][2]) {
      if (line[end][1]<line[low][1]) low=end;
      if (line[end][1]>line[high][1]) high=end;
      end++;
    }
    result.push(line[begin]);
    const bucket = i => Math.floor(line[i][0]/step);
    for (let i=begin+1,j; i<end-1; i=j) {
      j=i+1;
      while (j<end-1 && bucket(j)===bucket(i)) j++;
      const [x,y]=result.at(-1), [nx,ny]=line[j];
      let best=i, area=-1;
      for (let k=i; k<j; k++) {
        const [px,py]=line[k];
        const a=Math.abs((nx-x)*(py-y)-(ny-y)*(px-x));
        if (a>area) { area=a; best=k; }
      }
      const extrema=[low,high].filter(k=>k>=i && k<j);
      if (extrema.length) {
        for (const k of extrema.sort((a,b)=>a-b)) result.push(line[k]);
      } else result.push(line[best]);
    }
    if (end>begin+1) result.push(line[end-1]);
  }
  return result;
};
