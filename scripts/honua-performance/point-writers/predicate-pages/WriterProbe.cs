// This probe runs in a separate process against each unchanged managed server publish.
using System.Collections.Immutable;
using System.Diagnostics;
using System.Linq.Expressions;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text.Json;
using Honua.Core.Configuration;
using Honua.Core.Features.FeatureStore.Domain;
using Honua.Core.Features.FeatureStore.ReadOnlyProviders;
using Honua.Core.Features.Metadata.Domain.V2;
using Honua.Core.Features.Shared.Models;
using Honua.Infrastructure.GeoJson;
using Honua.Infrastructure.Services;
using Honua.Protocols.Ogc.Api.Features;
using Honua.Protocols.Ogc.Common;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Options;
using NetTopologySuite.Geometries;
using NetTopologySuite.IO;

internal static class WriterProbe
{
    private const BindingFlags PrivateStatic = BindingFlags.NonPublic | BindingFlags.Static;
    private static readonly Type Handler = typeof(OgcFeaturesQueryHandler);
    private delegate GeoJsonFeature MaterializeFeature(Feature feature, MetadataV2Object resource,
        AxisOrder axes, OgcFeaturesGeometryServices geometry, ImmutableHashSet<string>? properties,
        ImmutableArray<Link>? links, GeoJsonFeatureBaseBuilder.PreparedSchema? schema);

    private static ImmutableArray<Link> CollectionLinks(Uri uri)
    {
        var config = new ConfigurationBuilder().AddInMemoryCollection(
            new Dictionary<string, string?> { ["Public:BaseUrl"] = uri.GetLeftPart(UriPartial.Authority) }).Build();
        using var services = new ServiceCollection().AddSingleton<IConfiguration>(config).BuildServiceProvider();
        var request = new DefaultHttpContext { RequestServices = services }.Request;
        request.Scheme = uri.Scheme;
        request.Host = new HostString(uri.Host, uri.Port);
        request.Path = uri.AbsolutePath;
        request.QueryString = new QueryString(uri.Query);
        return (ImmutableArray<Link>)Handler.GetMethod("BuildItemsLinks", PrivateStatic)!.Invoke(null,
            [request, "1", uri.GetLeftPart(UriPartial.Path), "application/json", 100, 0, 1000000, true])!;
    }

    private static Func<ReadOnlyMemory<byte>> Baseline(ImmutableArray<Feature> page,
        MetadataV2Object resource, OgcFeaturesGeometryServices geometry, ImmutableArray<Link> links)
    {
        var materialize = Handler.GetMethods(PrivateStatic)
            .Single(m => m.Name == "ToOgcFeature" && m.GetParameters()[0].ParameterType == typeof(Feature))
            .CreateDelegate<MaterializeFeature>();
        return () =>
        {
            GeoJsonFeatureBaseBuilder.PreparedSchema? schema = null;
            var features = page.Select(feature => materialize(feature, resource, AxisOrder.EastNorth,
                geometry, null, null, schema ??= new(resource, false))).ToArray();
            var collection = OgcGeoJsonFeatureBuilder.CreateCollectionWithOwnedFeatures(features, null, links);
            return OgcFeaturesQueryHandler.CreateMaterializedFeatureCollectionPayload(collection).Bytes;
        };
    }

    private static Func<ReadOnlyMemory<byte>> Candidate(ImmutableArray<Feature> page,
        MetadataV2Object resource, OgcFeaturesGeometryServices geometry, ImmutableArray<Link> links)
    {
        // Bind private production code once. Allocate its request context inside each measured call.
        var context = Handler.GetNestedType("DirectFeaturePayloadContext", BindingFlags.NonPublic)!;
        MemberBinding Set(string name, object value) =>
            Expression.Bind(context.GetProperty(name)!, Expression.Constant(value));
        var init = Expression.MemberInit(Expression.New(context),
            Set("Resource", resource), Set("GeometryServices", geometry), Set("AxisOrder", AxisOrder.EastNorth),
            Set("Links", links), Set("NormalizeFeatureIds", true));
        var method = Handler.GetMethod("CreateDirectFeatureCollectionPayload", PrivateStatic)!;
        var call = Expression.Call(method, Expression.Constant(page), init);
        return Expression.Lambda<Func<ReadOnlyMemory<byte>>>(Expression.Property(call, "Bytes")).Compile();
    }

    private static MetadataV2Field Field(string name, MetadataV2FieldType type,
        int? length = null, params string[] roles) => new()
        {
            Name = name, Type = type, Title = name, Alias = name, SemanticRoles = roles,
            Editable = type != MetadataV2FieldType.Geometry, Length = length,
            Description = type == MetadataV2FieldType.Geometry ? "Geometry" : null,
            Nullable = type == MetadataV2FieldType.Geometry
        };

    public static void Main(string[] args)
    {
        var resource = new MetadataV2Object
        {
            Type = MetadataV2ObjectType.FeatureDataset,
            Spatial = new() { PrimaryGeometryField = "geom", GeometryType = MetadataV2GeometryType.Point },
            SchemaFields = [
                Field("id", MetadataV2FieldType.Integer, null, "id.primary"),
                Field("feature_name", MetadataV2FieldType.String, 100),
                Field("category", MetadataV2FieldType.String, 20),
                Field("status", MetadataV2FieldType.String, 20),
                Field("priority", MetadataV2FieldType.Integer),
                Field("temperature", MetadataV2FieldType.Double),
                Field("population", MetadataV2FieldType.Integer),
                Field("created_at", MetadataV2FieldType.DateTime),
                Field("updated_at", MetadataV2FieldType.DateTime),
                Field("country_code", MetadataV2FieldType.String, 2),
                Field("description", MetadataV2FieldType.String),
                Field("geom", MetadataV2FieldType.Geometry, null, "geometry.primary")
            ]
        };
        var options = Options.Create(new LimitsOptions());
        var geometry = new OgcFeaturesGeometryServices(new GeometryService(options),
            new WellKnownCoordinateTransformService(), options);
        var wkb = new WKBWriter(ByteOrder.LittleEndian);
        using var input = JsonDocument.Parse(File.ReadAllBytes(args[1]));
        var writers = new Dictionary<string, Func<ReadOnlyMemory<byte>>>();
        foreach (var filter in input.RootElement.EnumerateObject())
        {
            var links = CollectionLinks(new Uri(filter.Value.GetProperty("url").GetString()!));
            var page = filter.Value.GetProperty("rows").EnumerateArray().Select(row =>
            {
                var props = row.GetProperty("attributes");
                var attributes = props.EnumerateObject().ToImmutableDictionary(p => p.Name,
                    p => JsonElementConverter.ConvertToScalar(p.Value), StringComparer.OrdinalIgnoreCase);
                var id = props.GetProperty("id").GetInt64();
                var point = new Point(row.GetProperty("x").GetDouble(), row.GetProperty("y").GetDouble());
                return Feature.Create(id, wkb.Write(point), attributes.SetItem("objectid", id));
            }).ToImmutableArray();
            var write = args[0] == "baseline" ? Baseline(page, resource, geometry, links)
                : Candidate(page, resource, geometry, links);
            writers.Add(filter.Name, write);
            File.WriteAllBytes(Path.Combine(args[2], args[0] + "-" + filter.Name + ".json"), write().Span);
        }
        Console.WriteLine($"ready\t{RuntimeInformation.FrameworkDescription}\t{System.Runtime.GCSettings.IsServerGC}");
        string? line;
        while ((line = Console.ReadLine()) is not null)
        {
            var command = line.Split(' ');
            var write = writers[command[0]];
            var count = int.Parse(command[1]);
            var start = Stopwatch.GetTimestamp();
            var before = GC.GetAllocatedBytesForCurrentThread();
            for (var i = 0; i < count; i++) write();
            var allocated = GC.GetAllocatedBytesForCurrentThread() - before;
            var ms = Stopwatch.GetElapsedTime(start).TotalMilliseconds;
            Console.WriteLine(FormattableString.Invariant($"{ms / count:F9}\t{(double)allocated / count:F3}"));
        }
    }
}
