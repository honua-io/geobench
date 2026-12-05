using System.Data.Common;
using System.Diagnostics;
using System.Diagnostics.Metrics;
using System.Reflection;

public static class StartupHook
{
    private const string Pending = "db.client.connection.npgsql.pending_requests";
    private const string TimeoutCount = "db.client.connection.npgsql.timeouts";
    private const string Created = "db.client.connection.npgsql.create_time";
    private const string Executing = "db.client.operation.npgsql.executing";
    private const string Limit = "db.client.connection.max";
    private static readonly MeterListener Listener = new();
    private static readonly Dictionary<string, Pool> Pools = new();
    private static readonly object Sync = new();
    private static string? directory;
    private static string? lastMarker;
    private static Timer? timer;

    private sealed class Pool(int id)
    {
        public int Id = id, Limit, Depth, Peak, Starts, Stops, Timeouts, Commands, Opens;
        public long LastTick, Area;
    }

    public static void Initialize()
    {
        Listener.InstrumentPublished = (instrument, listener) =>
        {
            if (instrument.Meter.Name == "Npgsql" &&
                instrument.Name is Pending or TimeoutCount or Created or Executing or Limit)
                listener.EnableMeasurementEvents(instrument);
        };
        Listener.SetMeasurementEventCallback<int>((instrument, value, tags, _) =>
        {
            if (instrument.Name == Executing && value < 0) return;
            lock (Sync)
            {
                var pool = GetPool(tags);
                switch (instrument.Name)
                {
                    case Limit: pool.Limit = value; break;
                    case TimeoutCount: pool.Timeouts += value; break;
                    case Executing: pool.Commands += value; break;
                    case Pending:
                        var now = Stopwatch.GetTimestamp();
                        pool.Area += pool.Depth * (now - pool.LastTick);
                        pool.LastTick = now;
                        pool.Depth += value;
                        if (value > 0) pool.Starts += value;
                        else pool.Stops -= value;
                        pool.Peak = Math.Max(pool.Peak, pool.Depth);
                        break;
                }
            }
        });
        Listener.SetMeasurementEventCallback<double>((instrument, value, tags, _) =>
        {
            lock (Sync) GetPool(tags).Opens++;
        });
        Listener.Start();
        directory = Environment.GetEnvironmentVariable("HONUA_POOL_PROBE_PATH");
        if (!string.IsNullOrEmpty(directory))
            timer = new Timer(_ => CheckMarker(), null, 0, 200);
    }

    private static Pool GetPool(ReadOnlySpan<KeyValuePair<string, object?>> tags)
    {
        foreach (var tag in tags)
        {
            if (tag.Key != "db.client.connection.pool.name" || tag.Value is not string name) continue;
            if (!Pools.TryGetValue(name, out var pool)) Pools.Add(name, pool = new Pool(Pools.Count + 1));
            return pool;
        }
        throw new InvalidOperationException("Expected an Npgsql pool name tag.");
    }

    private static void CheckMarker()
    {
        lock (Sync)
        {
            var path = Path.Combine(directory!, "marker");
            if (!File.Exists(path)) return;
            var marker = File.ReadAllText(path).Trim();
            if (marker == lastMarker || Pools.Values.Any(p => p.Depth != 0)) return;
            // The wrapper always supplies its own simple file names through an atomic rename.
            if (marker != Path.GetFileName(marker) ||
                !(marker.StartsWith("begin-") || marker.StartsWith("end-"))) return;
            var report = Snapshot(marker.StartsWith("begin-"));
            File.WriteAllText(Path.Combine(directory!, marker + ".tmp"), report);
            File.Move(Path.Combine(directory!, marker + ".tmp"), Path.Combine(directory!, marker + ".csv"), true);
            lastMarker = marker;
        }
    }

    private static string Snapshot(bool reset)
    {
        lock (Sync)
        {
            Listener.RecordObservableInstruments();
            var rows = new List<string> {
                "pool_id,driver_limit,commands,physical_opens,wait_starts,wait_ends,pool_timeouts,peak_pending,wait_ms,end_pending"
            };
            foreach (var pool in Pools.Values)
            {
                if (pool.Depth != 0) throw new InvalidOperationException("Measurement boundary has active waiters.");
                rows.Add(FormattableString.Invariant(
                    $"{pool.Id},{pool.Limit},{pool.Commands},{pool.Opens},{pool.Starts},{pool.Stops},{pool.Timeouts},{pool.Peak},{pool.Area * 1000.0 / Stopwatch.Frequency:F6},{pool.Depth}"));
                if (!reset) continue;
                pool.Starts = pool.Stops = pool.Peak = pool.Timeouts = pool.Commands = pool.Opens = 0;
                pool.Area = 0;
            }
            return string.Join('\n', rows) + "\n";
        }
    }

    // Run separately from Honua against the private fixture to validate the listener's measurement.
    public static async Task Main()
    {
        Initialize();
        var assembly = Assembly.LoadFrom("/candidate/Npgsql.dll");
        var type = assembly.GetType("Npgsql.NpgsqlConnection", throwOnError: true)!;
        var connectionString = Environment.GetEnvironmentVariable("ConnectionStrings__DefaultConnection") +
            ";MaxPoolSize=1;MinPoolSize=0;Application Name=geobench-pool-check";
        await using var first = (DbConnection)Activator.CreateInstance(type, connectionString)!;
        await using var second = (DbConnection)Activator.CreateInstance(type, connectionString)!;
        await first.OpenAsync();
        Snapshot(true);
        var waiter = second.OpenAsync();
        await Task.Delay(150);
        await first.CloseAsync();
        await waiter;
        await second.CloseAsync();
        Console.Write(Snapshot(false));
    }
}
