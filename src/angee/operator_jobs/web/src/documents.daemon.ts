import { graphql } from "@angee/gql/operator";

export const WorkerServices = graphql(`
  query WorkerServices {
    services { name status outcome restarts }
    latestJobRun { id rootJob status currentStep startedAt }
  }
`);
